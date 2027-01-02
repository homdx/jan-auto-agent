"""tools/contest/target_profile.py — the target-owned test contract.

A round runs on one repository: jan-auto-agent itself or an external target.
The host roster (`ContestConfig`, `load_roster`) describes the host's
`contest.ini`; it is not the target's test contract. This module loads the
target-owned `contest-target.json` instead, and is the only place a target's
roots, commands and cross mode are read from.

Version 1 shape::

    {
      "version": 1,
      "test_roots": ["tests"],
      "test_file_required": true,
      "cross_mode": "pytest",
      "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
      "selected_test_command": ["python3", "-m", "pytest", "{test_files}"]
    }

`test_file_required` is optional and defaults to true. `cross_mode` is required
and is exactly `pytest` or `command`; it selects the cross-cell behaviour, so
nothing infers rename/import semantics from a command string. `test_roots` is
the one root list for changed-test discovery, test-file counting, harvest and
cross tests. `selected_test_command` is optional only in pytest mode (the
documented default is `["python3", "-m", "pytest", "{test_files}"]`); in command
mode it is required and must be a non-empty argv array.

Commands are argv arrays run with `shell=False` in the candidate tree. Only
whole argv elements may be placeholders: `{repo}` (one absolute candidate root),
`{test_roots}` (one argument per normalized root) and `{test_files}` (one
argument per selected relative test file). Embedded, unknown and unresolved
placeholders are `TargetConfigError`.

The profile is part of the evidence: the judge reads it from the pinned base,
never from an entrant's worktree, so a candidate cannot disable a required test
or change the command by editing `contest-target.json`. A candidate's edit to
that file is an ordinary candidate change.
"""

from __future__ import annotations

import hashlib
import os
import signal
import json
import posixpath
import re
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Iterable, Literal, Sequence

__all__ = [
    "BUILTIN_DEFAULTS",
    "LEGACY_DEFAULTS",
    "TargetConfigError",
    "TargetProfile",
    "expand_command",
    "invokes_pytest",
    "load_target_profile",
    "normalize_root",
    "profile_blob",
    "profile_sha256",
    "read_profile_blob",
    "run_command",
    "run_profile_tests",
    "select_changed_files",
    "validate_profile",
    "verify_workspace",
    "pinned_bytes",
]

#: The target-owned file, read from the pinned base commit.
PROFILE_FILENAME = "contest-target.json"

#: The profile versions this loader knows.
CURRENT_VERSION = 1

#: The exact bytes hashed when no profile file exists. The host keeps its built-in
#: defaults; an external target that has none falls back to the legacy behaviour and
#: is marked LEGACY_DEFAULTS, never silently treated as verified.
BUILTIN_DEFAULTS = "BUILTIN_DEFAULTS:v1"
LEGACY_DEFAULTS = "LEGACY_DEFAULTS:v1"

#: The modes recorded for an absent profile.
BUILTIN_MODE = "BUILTIN_DEFAULTS"
LEGACY_MODE = "LEGACY_DEFAULTS"

#: Modes recorded for a profile that was read.
READ_MODE = "PROFILE"

_PLACEHOLDER_RE = re.compile(r"\{(repo|test_roots|test_files)\}")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class TargetConfigError(ValueError):
    """A target profile is malformed, unsupported or not usable.

    A named refusal, never a fallback: the caller prints this and the round
    refuses before a model or a test runs.
    """


@dataclass(frozen=True)
class TargetProfile:
    """A validated target test contract.

    `path` and `sha256` identify the profile blob that was read (the exact bytes
    of `contest-target.json` at the pinned commit, or the sentinel constant when
    the file is absent). `mode` is BUILTIN_DEFAULTS, LEGACY_DEFAULTS or PROFILE.
    """

    version: int
    test_roots: tuple[str, ...]
    cross_mode: Literal["pytest", "command"]
    full_test_command: tuple[str, ...]
    selected_test_command: tuple[str, ...] | None
    test_file_required: bool = True
    path: str | None = None
    sha256: str | None = None
    mode: str = BUILTIN_MODE
    #: The target's real path, when the loader knows it (WORKFLOW-1's RoundState identity).
    target: str | None = None
    #: The profile as parsed, kept for diagnostics and the identity record.
    raw: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def is_profile(self) -> bool:
        """True when a real profile file was read, as opposed to a default."""
        return self.mode == READ_MODE

    @property
    def default_selected_command(self) -> tuple[str, ...]:
        """The pytest default used when a pytest profile omits the selected command."""
        return ("python3", "-m", "pytest", "{test_files}")

    def selected(self) -> tuple[str, ...]:
        """The selected command, filling in the documented pytest default."""
        if self.selected_test_command is not None:
            return self.selected_test_command
        if self.cross_mode == "pytest":
            return self.default_selected_command
        raise TargetConfigError("cross_mode: command needs selected_test_command")

    def roots(self) -> tuple[str, ...]:
        """The normalized root list (validated, trailing separators removed)."""
        return tuple(_normalize_root(r) for r in self.test_roots)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def profile_sha256(data: bytes | str) -> str:
    """The SHA-256 of *data*'s UTF-8 bytes (or its bytes when given bytes)."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    return _sha256_bytes(data)


def profile_blob(mode: str) -> bytes:
    """The exact bytes hashed for an absent profile."""
    text = BUILTIN_DEFAULTS if mode == BUILTIN_MODE else LEGACY_DEFAULTS
    return text.encode("utf-8")


def read_profile_blob(repo, base_sha: str = "HEAD") -> tuple[bytes | None, str | None]:
    """Read `contest-target.json` from *base_sha* in *repo*.

    Returns `(None, None)` for a confirmed absence, `(data, path)` for the exact
    blob bytes, and raises `TargetConfigError` when git cannot answer at all — a
    missing commit or an unreadable tree is not the same thing as an absent file,
    and must not be read as one. The base is resolved to a commit and its tree
    is read first, so a bad base is a refusal rather than an absence; once the
    commit and tree are readable, a missing profile path is absence.
    """
    repo = Path(repo)
    base_sha = str(base_sha or "HEAD")

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(repo), *args],
                             capture_output=True, timeout=60)

    resolved = git("rev-parse", "--verify", f"{base_sha}^{{commit}}")
    if resolved.returncode != 0:
        raise TargetConfigError(f"git cannot resolve base {base_sha} in {repo}: "
                                f"{resolved.stderr.decode('utf-8', 'replace').strip()}")
    base_sha = resolved.stdout.decode().strip()
    entry = git("ls-tree", base_sha, "--", PROFILE_FILENAME)
    if entry.returncode:
        raise TargetConfigError(f"cannot inspect {PROFILE_FILENAME} at {base_sha}")
    if not entry.stdout:
        return None, None
    if entry.stdout.split()[0] not in (b"100644", b"100755"):
        raise TargetConfigError(f"{PROFILE_FILENAME} must be a regular file")
    data = git("show", f"{base_sha}:{PROFILE_FILENAME}")
    if data.returncode != 0:
        raise TargetConfigError(f"git cannot read {base_sha}:{PROFILE_FILENAME} in {repo}: "
                                f"{data.stderr.decode('utf-8', 'replace').strip()}")
    return data.stdout, PROFILE_FILENAME


def _normalize_root(root: str) -> str:
    """Normalize one test root: trailing separators removed, `/` separators.

    Rejects the roots that would let a test live outside the candidate tree or
    collide with another root: empty, `.`, drive-qualified, absolute, containing
    a `.`/`..` component, or duplicating another root.
    """
    if not isinstance(root, str):
        raise TargetConfigError(f"test root is not a string: {root!r}")
    if "\0" in root:
        raise TargetConfigError(f"test root contains NUL: {root!r}")
    text = root.replace("\\", "/")
    while text.endswith("/"):
        text = text[:-1]
    if not text:
        raise TargetConfigError("test root is empty")
    if _DRIVE_RE.match(text):
        raise TargetConfigError(f"test root is drive-qualified: {root!r}")
    if text.startswith("/"):
        raise TargetConfigError(f"test root is absolute: {root!r}")
    parts = text.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise TargetConfigError(f"test root is empty, dot or escaping: {root!r}")
    return text


#: Public spelling of :func:`_normalize_root` for callers that validate roots.
normalize_root = _normalize_root


def _validate_root_list(roots: object) -> tuple[str, ...]:
    if not isinstance(roots, (list, tuple)) or not roots:
        raise TargetConfigError("test_roots must be a non-empty array of strings")
    normalized = [_normalize_root(r) for r in roots]
    seen: set[str] = set()
    for root in normalized:
        if root in seen:
            raise TargetConfigError(f"duplicate test root: {root!r}")
        seen.add(root)
    return tuple(normalized)


def _require_argv(value: object, what: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not value:
        raise TargetConfigError(f"{what} must be a non-empty array of strings")
    argv: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise TargetConfigError(f"{what} must be an array of strings, got {item!r}")
        if "\0" in item:
            raise TargetConfigError(f"{what} contains a NUL byte")
        argv.append(item)
    if not argv[0].strip() or _PLACEHOLDER_RE.fullmatch(argv[0]):
        raise TargetConfigError(f"{what} needs a literal nonblank executable")
    return tuple(argv)


def _is_placeholder(item: str, name: str) -> bool:
    """True when *item* is exactly the `{name}` placeholder."""
    return item == "{" + name + "}"


def _validate_placeholders(argv: Sequence[str], what: str) -> None:
    """Only whole argv elements may be placeholders; embedded/unknown ones are errors."""
    for item in argv:
        if _PLACEHOLDER_RE.fullmatch(item):
            continue
        if "{" in item or "}" in item:
            raise TargetConfigError(f"{what} has an embedded or unknown placeholder: {item!r}")


def invokes_pytest(argv: Sequence[str]) -> bool:
    """Whether a command invokes pytest — wrappers and flags are allowed."""
    if not argv:
        return False
    # Accept launchers such as uv run pytest and python -m pytest. An
    # executable whose name merely starts with pytest is not a pytest command.
    for index, token in enumerate(argv):
        if Path(token).name.lower() in ("pytest", "py.test", "pytest.exe"):
            if not index or argv[index - 1] in ("-m", "--module", "run", "exec", "x", "spawn"):
                return True
    return False


def _parse_profile(data: bytes, path: str | None, mode: str = READ_MODE) -> TargetProfile:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TargetConfigError(f"{path or PROFILE_FILENAME} is not UTF-8: {exc}") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise TargetConfigError(f"{path or PROFILE_FILENAME} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise TargetConfigError(f"{path or PROFILE_FILENAME} must be a JSON object")

    if "selected_test_command" in raw and raw["selected_test_command"] is None:
        raise TargetConfigError("selected_test_command cannot be null")
    return validate_profile(TargetProfile(
        version=raw.get("version"), test_roots=raw.get("test_roots"),
        cross_mode=raw.get("cross_mode"), full_test_command=raw.get("full_test_command"),
        selected_test_command=raw.get("selected_test_command"),
        test_file_required=raw.get("test_file_required", True), path=path,
        sha256=profile_sha256(data), mode=mode, raw=raw))


def validate_profile(profile: TargetProfile) -> TargetProfile:
    """Re-validate an already-built profile; returns it unchanged.

    The loader does this on the parsed JSON; a caller that assembles a
    `TargetProfile` by hand gets the same checks (and the same errors).
    """
    roots = _validate_root_list(profile.test_roots)
    if not isinstance(profile.version, int) or isinstance(profile.version, bool) \
            or profile.version != CURRENT_VERSION:
        raise TargetConfigError(f"unsupported profile version {profile.version!r}")
    if profile.cross_mode not in ("pytest", "command"):
        raise TargetConfigError("cross_mode must be exactly 'pytest' or 'command'")
    if not isinstance(profile.test_file_required, bool):
        raise TargetConfigError("test_file_required must be a boolean")
    full = _require_argv(profile.full_test_command, "full_test_command")
    _validate_placeholders(full, "full_test_command")
    if any(_is_placeholder(item, "test_files") for item in full):
        raise TargetConfigError("full_test_command must not contain {test_files}")
    selected = profile.selected_test_command
    omitted = selected is None
    if omitted:
        if profile.cross_mode != "pytest":
            raise TargetConfigError("cross_mode: command requires selected_test_command")
        selected = ("python3", "-m", "pytest", "{test_files}")
    selected = _require_argv(selected, "selected_test_command")
    _validate_placeholders(selected, "selected_test_command")
    if sum(_is_placeholder(item, "test_files") for item in selected) != 1:
        raise TargetConfigError("selected_test_command must contain exactly one {test_files}")
    if profile.cross_mode == "pytest" and not invokes_pytest(selected):
        raise TargetConfigError(
            "cross_mode: pytest's selected_test_command must invoke pytest")
    return TargetProfile(
        version=profile.version, test_roots=roots, cross_mode=profile.cross_mode,
        full_test_command=full, selected_test_command=None if omitted else selected,
        test_file_required=profile.test_file_required, path=profile.path,
        sha256=profile.sha256, mode=profile.mode, target=profile.target,
        raw=dict(profile.raw))


def load_target_profile(repo, base_sha: str = "HEAD", *, host_repo=None,
                        external: bool | None = None, require_profile: bool = False,
                        warn=None, host=None) -> TargetProfile:
    """Load and validate the target profile at *base_sha* in *repo*.

    `host_repo` names the jan-auto-agent checkout; a repo equal to it (or, when
    no host is named and the repo is the CWD) uses BUILTIN_DEFAULTS when no
    profile exists. Any other repo is external: no profile means LEGACY_DEFAULTS
    with a warning (unless `require_profile`), and a malformed or unsupported
    profile is a `TargetConfigError` — never a fallback.

    The profile is read from the pinned commit, so a working tree's copy cannot
    change the contract. `warn` is called with the warning text (a no-op when
    None); the return value carries the mode and hash so the caller records it.
    """
    repo = Path(repo).resolve()
    if host_repo is None:
        host_repo = host
    if external is None:
        if host_repo is not None:
            external = repo != Path(host_repo).resolve()
        else:
            external = repo != Path.cwd().resolve()
    try:
        data, path = read_profile_blob(repo, base_sha)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TargetConfigError(f"cannot read profile at {base_sha}: {exc}") from exc
    if data is None:
        mode = BUILTIN_MODE if not external else LEGACY_MODE
        if external and require_profile:
            raise TargetConfigError(f"{repo}@{base_sha} has no {PROFILE_FILENAME} "
                                    f"and the profile is required")
        if external and warn is not None:
            warn(f"no {PROFILE_FILENAME} at {base_sha} in {repo}: using the legacy "
                 f"defaults (LEGACY_DEFAULTS); this target is not fully verified")
        return TargetProfile(
            version=CURRENT_VERSION,
            test_roots=("tests", "tests_bugfix", ".smoke_tests", ".regression_tests"),
            cross_mode="pytest",
            full_test_command=("python3", "-m", "pytest", "{test_roots}"),
            selected_test_command=("python3", "-m", "pytest", "{test_files}"),
            test_file_required=True,
            path=None,
            sha256=profile_sha256(profile_blob(mode)),
            mode=mode,
            target=str(repo),
        )
    profile = _parse_profile(data, path, READ_MODE)
    profile = replace(profile, target=str(repo))
    return profile


def expand_command(argv: Sequence[str], repo, roots: Iterable[str],
                   files: Iterable[str] = ()) -> list[str]:
    """Expand an argv command's exact placeholders into arguments.

    `{repo}` is one absolute candidate root; `{test_roots}` one argument per
    root; `{test_files}` one argument per selected relative file. Any other
    placeholder — embedded, unknown or unresolved — is `TargetConfigError`.
    """
    repo_abs = str(Path(repo).resolve())
    root_args = list(roots)
    file_args = list(files)
    out: list[str] = []
    for item in argv:
        if item == "{repo}":
            out.append(repo_abs)
        elif item == "{test_roots}":
            out.extend(root_args)
        elif item == "{test_files}":
            out.extend(file_args)
        else:
            # Only whole known placeholders are legal; anything else with a brace
            # is embedded, unknown or unresolved, and is a refusal.
            if "{" in item or "}" in item:
                raise TargetConfigError(f"unsupported or embedded placeholder: {item!r}")
            out.append(item)
    return out


def _validate_relative_path(path: str, root: str | None = None) -> str:
    """A selected/relative test path: nonblank, relative, no escaping, no NUL."""
    if not isinstance(path, str) or not path:
        raise TargetConfigError("a test file path is empty")
    if "\0" in path:
        raise TargetConfigError(f"a test file path contains NUL: {path!r}")
    if path.startswith("/") or _DRIVE_RE.match(path) or PurePosixPath(path).is_absolute():
        raise TargetConfigError(f"a test file path is absolute: {path!r}")
    parts = path.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise TargetConfigError(f"a test file path is empty, dot or escaping: {path!r}")
    if root is not None:
        root_parts = root.split("/")
        if parts[:len(root_parts)] != root_parts:
            raise TargetConfigError(f"{path!r} is not under the test root {root!r}")
    return path.replace("\\", "/")


def _safe_regular(path: Path, root: Path, repo_root: Path | None = None) -> bool:
    """True for a regular file or a repository-local single-hop file link.

    A symlink is accepted only when it names a relative target that stays
    inside *repo_root* (the repository when given, else *root*), is not itself
    a symlink (nested link), exists and is a regular file.  Repository-local
    single-hop tier links such as ``.smoke_tests/x.py -> ../tests/x.py`` are
    preserved; broken links, escaping links, directory links, special files and
    links reached through a symlinked directory are not test files.
    """
    boundary = Path(repo_root if repo_root is not None else root)
    boundary_abs = Path(os.path.abspath(boundary))
    root_abs = Path(os.path.abspath(root))

    def _components_clean(entry: Path, stop: Path) -> bool:
        current = Path(os.path.abspath(entry))
        while current != stop and current != current.parent:
            if current.is_symlink():
                return False
            current = current.parent
        return current == stop

    def _under(candidate: Path, base: Path) -> bool:
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            return False
        return resolved != base and base in resolved.parents

    try:
        path_abs = Path(os.path.abspath(path))
        try:
            path_abs.relative_to(root_abs)
        except ValueError:
            return False
        if path.is_symlink():
            link = os.readlink(path)
            if not isinstance(link, str) or "\0" in link or not link:
                return False
            if os.path.isabs(link) or _DRIVE_RE.match(link):
                return False
            target = Path(os.path.normpath(os.path.join(str(path.parent), link)))
            if target.is_symlink():
                return False
            if not target.is_file():
                return False
            if not _under(target, boundary.resolve()):
                return False
            if not _components_clean(path.parent, root_abs):
                return False
            if not _components_clean(target.parent, boundary_abs):
                return False
            return True
        if not path.is_file():
            return False
        if not _under(path, root.resolve()):
            return False
        return _components_clean(path.parent, root_abs)
    except (OSError, RuntimeError):
        return False


def _commit_mode(repo, ref: str, rel: str) -> str | None:
    """The git entry mode (100644, 120000, ...) of *rel* at *ref*, or None."""
    try:
        r = subprocess.run(["git", "-C", str(repo), "--literal-pathspecs", "ls-tree", ref, "--", rel],
                           capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TargetConfigError(f"cannot inspect {rel}: {exc}") from exc
    if r.returncode != 0:
        raise TargetConfigError(f"cannot inspect {rel}")
    fields = r.stdout.split()
    return fields[0] if fields else None


def pinned_bytes(repo, ref: str, rel: str) -> bytes:
    """Read the exact blob, allowing a single repository-local tier link."""
    def read(path):
        try:
            result = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "blob", f"{ref}:{path}"],
                capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            raise TargetConfigError(f"cannot read {ref}:{path}: {exc}") from exc
        if result.returncode:
            raise TargetConfigError(f"cannot read {ref}:{path}")
        return result.stdout

    if _commit_mode(repo, ref, rel) == "120000":
        link = os.fsdecode(read(rel))
        rel = posixpath.normpath(posixpath.join(posixpath.dirname(rel), link))
        if posixpath.isabs(rel) or rel == ".." or rel.startswith("../") or _DRIVE_RE.match(link):
            raise TargetConfigError(f"escaping test link: {rel}")
    if _commit_mode(repo, ref, rel) not in ("100644", "100755"):
        raise TargetConfigError(f"not a regular test: {rel}")
    return read(rel)


def blob_text(repo, ref: str, rel: str) -> str:
    return pinned_bytes(repo, ref, rel).decode("utf-8", "replace")


def select_changed_files(repo, base: str, roots: Sequence[str], *,
                        head: bool = True) -> list[str]:
    """The files *base*..candidate added or modified under *roots*, present.

    NUL-delimited paths, rename detection off and directory-boundary pathspecs
    (`tests` does not match `tests-other`). Deletions are excluded by keeping
    only paths that exist in the candidate as regular files; a symlink that
    leaves the root is not counted. Every path is counted once regardless of
    extension. `head=True` diffs the commit, `head=False` the worktree (so an
    uncommitted test is crossed too, as the judge's cross phase did).
    """
    repo = Path(repo)
    roots = tuple(_normalize_root(r) for r in roots)
    spec = ["diff", "--name-only", "-z", "--no-renames"]
    if head:
        spec.append(f"{base}^{{commit}}")
        spec.append("HEAD")
    else:
        spec.append(base)
    spec.extend(["--", *(f":(top,literal){root}/" for root in roots)])
    try:
        r = subprocess.run(["git", "-C", str(repo), *spec], capture_output=True,
                           timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TargetConfigError(f"git diff failed in {repo}: {exc}") from exc
    if r.returncode != 0:
        raise TargetConfigError(f"git diff failed in {repo}: "
                                f"{r.stderr.decode('utf-8', 'replace').strip()}")
    paths = [p.decode("utf-8", "surrogateescape") for p in r.stdout.split(b"\0") if p]
    if not head:
        # The worktree may hold an uncommitted new test file that `git diff` cannot
        # name; include it (present, regular, under a root) so the cross sees it.
        try:
            untracked = subprocess.run(
                ["git", "-C", str(repo), "ls-files", "--others", "--exclude-standard", "-z",
                 *([f":(top){root}" for root in roots])],
                capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            untracked = None
        if untracked is not None and untracked.returncode == 0:
            paths.extend(p.decode("utf-8", "surrogateescape")
                        for p in untracked.stdout.split(b"\0") if p)
    seen: set[str] = set()
    out: list[str] = []
    for rel in paths:
        if rel in seen:
            continue
        seen.add(rel)
        if any(_same_root(rel, root) for root in roots):
            if head:
                if _commit_mode(repo, "HEAD", rel) is not None:
                    pinned_bytes(repo, "HEAD", rel)
                    out.append(rel)
            else:
                # The path may belong to any root, so check it against each.
                if any(_safe_regular(repo / rel, repo / root, repo_root=repo)
                       for root in roots):
                    out.append(rel)
    return out


def _same_root(rel: str, root: str) -> bool:
    return rel.startswith(root + "/")


@dataclass
class CommandResult:
    """The explicit outcome of one command run — never a pass on an error."""

    status: Literal["PASS", "FAIL", "TIMEOUT", "SPAWN_ERROR", "NOT RUN", "NOT APPLICABLE"]
    exit_code: int | None
    stdout: str
    stderr: str
    command: list[str]
    duration: float
    error: str = ""

    @property
    def passed(self) -> bool:
        return self.status == "PASS"

    def summary(self) -> str:
        if self.status == "NOT RUN":
            return f"NOT RUN ({self.error})"
        return self.status


def run_command(argv: Sequence[str], cwd, *, budget_sec: float | None = None,
                timeout_sec: float | None = None) -> CommandResult:
    """Run *argv* (never a shell) in *cwd*, bounded by *budget_sec* or *timeout_sec*.

    Exit zero is PASS. A non-zero exit is FAIL, including pytest's collection
    error. A timeout is TIMEOUT (the process group is ended), a missing or
    unexecutable program SPAWN_ERROR, and an empty argv NOT RUN. Only a clean
    exit zero can pass.
    """
    cmd = list(argv)
    if not cmd:
        return CommandResult("NOT RUN", None, "", "", [], 0.0, "no command")
    start = _now()
    # Redirect output to files instead of pipes. A detached descendant can
    # inherit stdout/stderr after the command leader exits; communicate() would
    # wait for EOF forever even after the leader's process group was killed.
    with tempfile.TemporaryFile() as out_file, tempfile.TemporaryFile() as err_file:
        try:
            proc = subprocess.Popen(cmd, cwd=str(cwd), stdout=out_file,
                                    stderr=err_file, start_new_session=True)
        except (OSError, ValueError) as exc:
            return CommandResult("SPAWN_ERROR", None, "", "", cmd, _now() - start,
                                f"could not start {cmd[0]!r}: {exc}")
        limit = budget_sec or timeout_sec
        timed_out = False
        try:
            proc.wait(timeout=limit if limit and limit > 0 else None)
        except subprocess.TimeoutExpired:
            timed_out = True
        except BaseException:
            _terminate_group(proc)
            raise
        if timed_out or proc.returncode is not None:
            # Also clean up same-group children when the command leader exits
            # normally; they must not outlive a suite invocation.
            _terminate_group(proc)
        out_file.seek(0)
        err_file.seek(0)
        stdout, stderr = _decode(out_file.read()), _decode(err_file.read())
    if timed_out:
        return CommandResult("TIMEOUT", None, stdout, stderr, cmd, _now() - start,
                             f"timed out after {limit:g}s")
    code = proc.returncode
    status = "PASS" if code == 0 else "FAIL"
    return CommandResult(status, code, stdout, stderr, cmd, _now() - start)


def _now() -> float:
    import time
    return time.monotonic()


def _decode(data) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return str(data)


def _terminate_group(proc) -> None:
    """Best-effort bounded cleanup; timeout handling must never wait forever."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        except OSError:
            # If group signalling is unavailable, still try the leader itself.
            try:
                (proc.terminate if sig == signal.SIGTERM else proc.kill)()
            except (OSError, ProcessLookupError):
                pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            continue
        except (OSError, subprocess.SubprocessError):
            continue
    # Reap promptly when possible, but preserve the command's TIMEOUT verdict
    # if the OS cannot complete termination within this final bound.
    try:
        proc.wait(timeout=0.5)
    except (subprocess.TimeoutExpired, OSError, subprocess.SubprocessError):
        pass


def run_profile_tests(cwd, profile: TargetProfile, *, budget_sec: float | None = None,
                      timeout_sec: float | None = None,
                      files: Sequence[str] | None = None,
                      repo=None, pytest_runner=None, sandbox=None,
                      private_dir=None, hidden_dirs=()) -> CommandResult:
    """Run a profile's full or selected command and return the structured result.

    WORKFLOW-5: *sandbox* plus *private_dir*/*hidden_dirs* launch the command
    through the same mount builder as the canary probe, so a candidate-authored
    or target-profile test cannot read observer private material.  Without a
    sandbox the behaviour is byte-for-byte the old local/remote dispatch.
    *files* selects the selected command (pytest collision-safe renaming is the
    caller's business — the files it names are the exact paths it passes);
    without it the full command runs with the harvest budget. In pytest mode a
    pytest exit 5 (no tests collected) is NOT RUN, not a pass. An optional
    ``pytest_runner`` may execute direct pytest argv remotely; non-pytest
    commands always retain the local ``shell=False`` path. When a sandbox is
    present the command runs locally inside it and the remote bridge is not
    used, so private evidence never reaches a remote pytest host.
    """
    root = Path(cwd).resolve()
    for rel in profile.roots():
        if not (root / rel).resolve().is_relative_to(root):
            return CommandResult("NOT RUN", None, "", "", [], 0.0, f"test root escapes tree: {rel}")
    if files is not None and not files:
        return CommandResult("NOT APPLICABLE", None, "", "", [], 0.0, "no selected tests")
    if files is None:
        roots = profile.roots()
        if profile.mode != READ_MODE and profile.sha256:
            # Synthesized defaults list every conventional root; a target need
            # not have them all, and pytest exits 4 on a missing path.
            roots = tuple(rel for rel in roots if (root / rel).is_dir())
            if not roots:
                return CommandResult("NOT RUN", None, "", "", [], 0.0,
                                     "none of the default test roots exists")
        argv = expand_command(profile.full_test_command, repo or cwd, roots)
        budget = budget_sec
    else:
        for file in files:
            _validate_relative_path(file)
            if not (root / file).resolve().is_relative_to(root):
                raise TargetConfigError(f"selected test escapes tree: {file}")
        argv = expand_command(profile.selected(), repo or cwd, profile.roots(), files)
        budget = timeout_sec
    # A host may provide the same remote pytest bridge used by legacy harvests.
    # Keep target commands argv-based and only hand commands that are actually
    # pytest to that bridge; arbitrary profile commands stay shell-free/local.
    if sandbox is not None and private_dir is not None:
        try:
            if hasattr(sandbox, "prepare_prefix"):
                prefix, proof = sandbox.prepare_prefix(
                    private_dir, [root], [root],
                    hidden_dirs=tuple(hidden_dirs), cwd=root)
                if not getattr(proof, "ok", False):
                    return CommandResult(
                        "NOT RUN", None, "", "", list(argv), 0.0,
                        "infrastructure: isolation proof failed: "
                        + (getattr(proof, "reason", "") or "unknown boundary failure"))
                isolated = list(prefix) + list(argv)
            elif hasattr(sandbox, "prove_candidate_denied"):
                proof = sandbox.prove_candidate_denied(
                    private_dir, [root], writable_paths=[root],
                    hidden_dirs=tuple(hidden_dirs), cwd=root)
                if not getattr(proof, "ok", False):
                    return CommandResult(
                        "NOT RUN", None, "", "", list(argv), 0.0,
                        "infrastructure: isolation proof failed: "
                        + (getattr(proof, "reason", "") or "unknown boundary failure"))
                isolated = list(sandbox.build_argv(
                    [private_dir], [root], [root], argv,
                    hidden_dirs=tuple(hidden_dirs), cwd=root))
            else:
                isolated = list(sandbox.build_argv(
                    [private_dir], [root], [root], argv,
                    hidden_dirs=tuple(hidden_dirs), cwd=root))
        except Exception as exc:  # noqa: BLE001 — broken boundary never passes
            return CommandResult(
                "NOT RUN", None, "", "", list(argv), 0.0,
                f"infrastructure: isolation failed: {type(exc).__name__}: {exc}")
        result = run_command(isolated, root, budget_sec=budget, timeout_sec=None)
    elif pytest_runner is not None and invokes_pytest(argv):
        result = pytest_runner(argv, cwd=cwd, budget_sec=budget)
    else:
        result = None
    if result is None:
        result = run_command(argv, cwd, budget_sec=budget, timeout_sec=None)
    if result.exit_code == 5 and invokes_pytest(argv):
        return CommandResult("NOT RUN", result.exit_code, result.stdout, result.stderr,
                            result.command, result.duration,
                            "pytest exit 5: no tests collected")
    return result


def _git_out(cwd, *args) -> str:
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                          text=True, errors="replace", timeout=120)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _common_dir(cwd) -> str:
    """The absolute git common directory (older git prints a relative --git-common-dir)."""
    out = _git_out(cwd, "rev-parse", "--git-common-dir")
    if not out:
        return ""
    path = Path(out)
    if not path.is_absolute():
        path = Path(cwd) / path
    try:
        return os.path.realpath(path)
    except (OSError, RuntimeError):
        return str(path)


def _git_ok(cwd, *args) -> bool:
    """True when git exits zero — for exit-status-only checks like ancestry."""
    try:
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                             timeout=120).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def verify_workspace(name: str, ws_path, kind: str, base_sha: str, commit: str | None, target_repo) -> tuple[bool, list[str]]:
    """Check one recorded workspace against the state and, when known, the target.

    Returns `(ok, reasons)`. A worktree must share the target's git common
    directory; a clone may have its own object store but its `origin` must be
    the target, the base must resolve in both stores, and the recorded commit
    must be HEAD and a descendant of the base inside the clone. A changed HEAD,
    a foreign origin, a missing object or a stale identity is a refusal, never
    a score. Dirty files do not fail this: the scored object is the commit.
    """
    reasons: list[str] = []
    if not isinstance(base_sha, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", base_sha):
        return False, [f"{name}: base must be a full commit ID"]
    if kind not in ("clone", "worktree"):
        return False, [f"{name}: unknown workspace kind {kind}"]
    path = Path(ws_path)
    if not path.is_absolute() or path.resolve() != path or path.resolve() == Path(target_repo).resolve():
        return False, [f"{name}: invalid workspace path {path}"]
    if not path.exists():
        return False, [f"{name}: workspace path {path} does not exist"]
    if kind == "clone" and not (path / ".git").is_dir():
        return False, [f"{name}: recorded clone is not a standalone repository"]
    if not (path / ".git").exists():
        return False, [f"{name}: {path} is not a git worktree or clone"]
    head = _git_out(path, "rev-parse", "HEAD")
    if not head:
        return False, [f"{name}: git cannot resolve HEAD in {path}"]
    if commit and head != commit:
        reasons.append(f"{name}: HEAD is {head[:12]}, the state records {commit[:12]}")
    if not _git_ok(path, "merge-base", "--is-ancestor", base_sha, head):
        reasons.append(f"{name}: base {base_sha[:12]} is not an ancestor of HEAD")
    if target_repo is not None:
        target = Path(target_repo)
        if kind == "worktree":
            # --absolute-git-common-dir: a top-level repo prints ".git" relative
            # to its own root, which would not compare equal to the worktree's
            # absolute path without resolving it against the right cwd.
            common = _common_dir(path)
            tcommon = _common_dir(target)
            if not common or not tcommon or common != tcommon:
                reasons.append(f"{name}: linked worktree does not share the target common directory")
        else:  # clone: independent object stores are expected, the origin must be the target
            origin = _git_out(path, "remote", "get-url", "origin")
            if not _same_origin(origin, target):
                reasons.append(f"{name}: origin {origin!r} is not the target {target}")
            if not _git_out(target, "rev-parse", "--verify", f"{base_sha}^{{commit}}"):
                reasons.append(f"{name}: the target cannot resolve the base {base_sha[:12]}")
            if not _git_out(path, "rev-parse", "--verify", f"{base_sha}^{{commit}}"):
                reasons.append(f"{name}: the clone cannot resolve the base {base_sha[:12]}")
            if commit and not _git_ok(path, "merge-base", "--is-ancestor", base_sha, commit):
                reasons.append(f"{name}: the recorded commit is not a descendant of the base")
    return (not reasons), reasons


def _same_origin(origin: str, target: Path) -> bool:
    """Whether a clone's origin URL points at *target* (a local path or file URL)."""
    if not origin:
        return False
    url = origin.strip()
    if url.startswith("file://"):
        url = url[len("file://"):]
    try:
        return Path(url).resolve() == Path(target).resolve()
    except (OSError, RuntimeError):
        return False
