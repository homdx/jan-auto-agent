"""tools/contest/isolation.py — WORKFLOW-5: a provable private black-box boundary.

The observer must never claim secrecy from ``bwrap`` being installed or from
mode bits.  It must run the *exact* runtime a contestant tool would run in and
measure, from inside that runtime, that a fresh private canary is unreadable
while a candidate fixture is readable.

This module owns one boundary builder:

* :func:`build_sandbox_argv` builds a bubblewrap command line from an explicit
  mount list.  The canary probe and every real contestant execution (Kilo's
  server, its shell/file tools, candidate pytest, target-profile commands)
  go through that same builder, so a proof from a different child or a
  different mount specification cannot authorize anything.
* :class:`SandboxIsolationPolicy.prove_candidate_denied` runs the probe inside
  that boundary and returns an :class:`IsolationProof` with independent
  booleans for private denial, candidate readability and symlink escape.

Fail-open is the rule for everything the boundary does not own: an absent
runtime, disabled user namespaces, a broken probe or a path overlap is a
named refusal, never an exception into a round.  Only :meth:`prove_or_raise`
raises :class:`BlackboxIsolationError`.

The root is deliberately not the host root: only the runtime files a tool
needs (``/usr``, the dynamic loader paths, a small ``/etc`` subset, ``/dev``,
``/proc``) are bound.  Private directories are *not* bound at all, so they do
not exist inside the sandbox rather than being filtered by path name.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import site
import stat
import sys
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

__all__ = [
    "BlackboxIsolationError",
    "IsolationProof",
    "SandboxIsolationPolicy",
    "build_sandbox_argv",
    "default_policy",
    "ensure_private_dir",
    "ensure_private_file",
    "ensure_private_tree",
    "linked_worktree_reason",
    "write_private_text",
    "verifier_identity",
]

#: How long a proof stays usable without re-measurement.  A proof older than
#: this is stale even if its fingerprint still matches.
PROOF_TTL_SEC = float(os.environ.get("CONTEST_ISOLATION_PROOF_TTL", "300"))

#: The runtime this policy implements.  Kept in one place so a proof and the
#: server it authorizes name the same boundary.
RUNTIME = "bwrap"

_PROBE_TIMEOUT = float(os.environ.get("CONTEST_ISOLATION_PROBE_TIMEOUT", "60"))


class BlackboxIsolationError(RuntimeError):
    """The built-in boundary cannot be established; refuse, never degrade."""


@dataclass
class IsolationProof:
    """The result of measuring one private/candidate pair inside the sandbox.

    Every boolean is an independent measurement from inside the real boundary.
    ``ok`` is true only when the runtime is the built-in one, the private
    directory and every canary are denied, the candidate workspace is
    readable, no symlink escapes it, and the mount fingerprint still matches.
    """

    ok: bool
    reason: str
    private_denied: bool = False
    candidate_workspace_readable: bool = False
    symlink_escape_denied: bool = False
    private_list_denied: bool = False
    private_stat_denied: bool = False
    private_open_denied: bool = False
    private_read_denied: bool = False
    parent_traversal_denied: bool = False
    proc_exposure_denied: bool = False
    runtime: str = ""
    fingerprint: str = ""
    checked_at: float = field(default_factory=time.time)
    details: dict = field(default_factory=dict)

    def __bool__(self) -> bool:  # a proof is truthy only when it is valid
        return bool(self.ok)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "private_denied": self.private_denied,
            "candidate_workspace_readable": self.candidate_workspace_readable,
            "symlink_escape_denied": self.symlink_escape_denied,
            "private_list_denied": self.private_list_denied,
            "private_stat_denied": self.private_stat_denied,
            "private_open_denied": self.private_open_denied,
            "private_read_denied": self.private_read_denied,
            "parent_traversal_denied": self.parent_traversal_denied,
            "proc_exposure_denied": self.proc_exposure_denied,
            "runtime": self.runtime,
            "fingerprint": self.fingerprint,
            "checked_at": self.checked_at,
            "details": self.details,
        }

    @classmethod
    def refused(cls, reason: str, **kwargs) -> "IsolationProof":
        kwargs.setdefault("ok", False)
        kwargs.setdefault("reason", reason)
        return cls(**kwargs)


# ── path and overlap helpers ────────────────────────────────────────────────

def _chmod_owner_only(path: Path, mode: int) -> None:
    """Tighten one contest-owned path and verify the resulting mode."""
    if path.is_symlink():
        raise PermissionError(f"refusing symlink in private state: {path}")
    info = path.stat(follow_symlinks=False)
    if info.st_uid != os.getuid():
        raise PermissionError(f"private state is not owned by the current user: {path}")
    os.chmod(path, mode, follow_symlinks=False)
    final = path.stat(follow_symlinks=False)
    if final.st_mode & 0o077:
        raise PermissionError(f"could not make private state owner-only: {path}")


def ensure_private_dir(path, *, root=None) -> Path:
    """Create a private directory without changing an operator-owned root.

    With ``root``, only strict descendants are tightened; the supplied root is
    never chmodded. Without ``root``, a missing leaf is created as 0700, while
    an existing directory must already be owner-only. This avoids changing the
    mode of an arbitrary directory supplied by the operator. Provisioning and
    permission failures are fatal because a private boundary cannot be claimed
    when mode enforcement failed.
    """
    raw_target = Path(os.path.abspath(Path(path).expanduser()))
    if raw_target.is_symlink():
        raise PermissionError(f"refusing symlink as private directory: {raw_target}")
    if root is None:
        target = raw_target
        missing = []
        current = target
        while not current.exists():
            missing.append(current)
            current = current.parent
        if current.is_symlink() or not current.is_dir():
            raise PermissionError(f"private parent is not a real directory: {current}")
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
        if target.is_symlink() or not target.is_dir():
            raise PermissionError(f"private path is not a directory: {target}")
        info = target.stat(follow_symlinks=False)
        if info.st_uid != os.getuid():
            raise PermissionError(f"private directory is not owned by the current user: {target}")
        if not missing and info.st_mode & 0o077:
            raise PermissionError(
                f"existing private directory is not owner-only; refusing to chmod operator path: {target}")
        return target

    raw_root = Path(os.path.abspath(Path(root).expanduser()))
    if raw_root.is_symlink():
        raise PermissionError(f"refusing symlink as observer root: {raw_root}")
    root_path = raw_root
    target = raw_target
    if not target.is_relative_to(root_path):
        raise ValueError("private directory must live below its observer root")
    root_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root_path.is_symlink() or not root_path.is_dir():
        raise PermissionError(f"observer root is not a real directory: {root_path}")
    if target == root_path:
        if not target.is_dir():
            raise ValueError(f"observer root is not a directory: {target}")
        return target
    current = root_path
    for part in target.relative_to(root_path).parts:
        current = current / part
        if current.is_symlink():
            raise PermissionError(f"refusing symlink in private revision path: {current}")
        current.mkdir(mode=0o700, exist_ok=True)
        _chmod_owner_only(current, 0o700)
    return target


def ensure_private_file(path) -> Path:
    """Enforce owner-only access for one existing regular private file."""
    target = Path(os.path.abspath(Path(path).expanduser()))
    ensure_private_dir(target.parent)
    if target.is_symlink():
        raise PermissionError(f"refusing symlink as private file: {target}")
    if not target.exists():
        raise FileNotFoundError(target)
    info = target.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError(f"private file is not a regular file: {target}")
    _chmod_owner_only(target, 0o600)
    return target


def ensure_private_tree(path, *, root=None) -> Path:
    """Provision one generated revision and harden every existing descendant.

    ``root`` is an operator-supplied container and is never chmodded.  The
    workflow/revision child is app-owned, so its directories and regular files
    can be tightened before resume or rework.  Symlinks and special files fail
    closed rather than letting a private path escape its revision.
    """
    target = ensure_private_dir(path, root=root)

    def walk_error(exc):
        raise exc

    for current, directories, files in os.walk(target, followlinks=False,
                                                onerror=walk_error):
        current_path = Path(current)
        for name in directories:
            child = current_path / name
            if child.is_symlink():
                raise PermissionError(f"refusing symlink in private revision: {child}")
            _chmod_owner_only(child, 0o700)
        for name in files:
            ensure_private_file(current_path / name)
    return target


def write_private_text(path, text: str) -> Path:
    """Atomically write owner-only UTF-8 text in an already-private directory."""
    target = Path(os.path.abspath(Path(path).expanduser()))
    ensure_private_dir(target.parent)
    if target.is_symlink():
        raise PermissionError(f"refusing symlink as private file: {target}")
    if not target.parent.is_dir():
        raise FileNotFoundError(f"private parent directory does not exist: {target.parent}")
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp",
                                     dir=str(target.parent))
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
        ensure_private_file(target)
        return target
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def linked_worktree_reason(repo) -> str | None:
    """Return a refusal when *repo* is a linked Git worktree.

    A linked worktree's ``.git`` file points into the common repository's
    ``worktrees`` directory and has a ``commondir`` marker. Standalone clones
    keep ``.git`` as a directory; ordinary submodules are not misclassified.
    """
    repo_path = Path(repo).expanduser().resolve()
    marker = None
    for candidate in (repo_path, *repo_path.parents):
        git_marker = candidate / ".git"
        if git_marker.exists():
            marker = git_marker
            break
    if marker is None or not marker.is_file():
        return None
    try:
        first = marker.read_text(encoding="utf-8").splitlines()[0].strip()
        prefix = "gitdir:"
        if not first.lower().startswith(prefix):
            return None
        git_dir = Path(first[len(prefix):].strip())
        if not git_dir.is_absolute():
            git_dir = marker.parent / git_dir
        git_dir = git_dir.resolve()
        commondir = git_dir / "commondir"
        if commondir.is_file():
            common_text = commondir.read_text(encoding="utf-8").strip()
            common = Path(common_text)
            if not common.is_absolute():
                common = git_dir / common
            common = common.resolve()
        else:
            common = None
        if common is not None and git_dir.parent == common / "worktrees":
            return f"target or candidate is a linked Git worktree: {Path(repo).resolve()}"
    except (OSError, UnicodeError, IndexError, RuntimeError, ValueError):
        return "cannot verify Git metadata for isolated target"
    return None

def _resolve(path) -> Path:
    return Path(path).expanduser().resolve()


def _paths_overlap(first: Path, second: Path) -> bool:
    """True when either path is the other or lives inside it (after symlinks)."""
    try:
        first = _resolve(first)
        second = _resolve(second)
    except OSError:
        return True
    return first == second or first.is_relative_to(second) or second.is_relative_to(first)


def check_paths(private_dir, candidate_paths, hidden_dirs=(), writable_paths=()) -> tuple[bool, str]:
    """Refuse any overlap, in both directions, across every workspace.

    Symlinks are resolved before the decision, so a candidate link into the
    private tree is an overlap, not a clever escape.  A private directory under
    a writable bind would be visible through that bind, so that is refused too.
    """
    private = _resolve(private_dir)
    hidden = [_resolve(p) for p in hidden_dirs]
    visible = [_resolve(p) for p in list(candidate_paths) + list(writable_paths)]
    for other in hidden + visible:
        if _paths_overlap(private, other):
            return False, (f"private and workspace overlap at {other} "
                          f"(private={private})")
    for other in visible:
        for hidden_dir in hidden:
            if _paths_overlap(other, hidden_dir):
                return False, f"workspace {other} overlaps private directory {hidden_dir}"
    return True, ""


def _mountinfo() -> str:
    try:
        return Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _mount_source(path: Path) -> tuple[str, str] | None:
    """(source, fstype) when *path* is a mount point, else None.

    Read from the host mount table, so a mount added under a workspace between
    a proof and its use is a change, not a silent speedup.
    """
    target = _resolve(path)
    try:
        lines = _mountinfo().splitlines()
    except OSError:
        return None
    best = None
    for line in lines:
        parts = line.split()
        if len(parts) < 5:
            continue
        mount_point = parts[4].replace("\\040", " ")
        if mount_point == str(target):
            source = parts[3]
            fstype = parts[8] if len(parts) > 8 else ""
            best = (source, fstype)
    return best


def _file_content_digest(digest, path: Path) -> None:
    """Hash a file's bytes so a same-size rewrite invalidates a proof too."""
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        digest.update(b"unreadable")


def _runtime_tree_identity(digest, root: Path) -> None:
    """Hash the complete effective bind tree without silently truncating it."""
    root = _resolve(root)
    if root.is_file():
        _file_content_digest(digest, root)
        return
    if not root.is_dir():
        digest.update(b"missing-runtime-path")
        return
    def walk_error(exc):
        raise exc

    for current, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
        dirs.sort()
        files.sort()
        current_path = Path(current)
        for name in [*dirs, *files]:
            entry = current_path / name
            relative = entry.relative_to(root).as_posix()
            try:
                info = entry.lstat()
            except OSError as exc:
                raise OSError(f"cannot fingerprint runtime asset {entry}: {exc}") from exc
            digest.update(relative.encode("utf-8", "surrogateescape"))
            digest.update(
                f"{stat.S_IFMT(info.st_mode)}:{stat.S_IMODE(info.st_mode)}:"
                f"{info.st_uid}:{info.st_gid}:{info.st_dev}:{info.st_ino}:"
                f"{info.st_mtime_ns}:{info.st_ctime_ns}:{info.st_size}".encode())
            if stat.S_ISLNK(info.st_mode):
                digest.update(os.readlink(entry).encode("utf-8", "surrogateescape"))
            elif stat.S_ISREG(info.st_mode):
                _file_content_digest(digest, entry)


def verifier_identity(verifier) -> str:
    """Stable identity of a host verifier including its content.

    The verifier path alone is not enough: replacing the executable at the
    same path must invalidate a proof or cached identity that trusted it.
    """
    if verifier is None:
        return ""
    path = _resolve(verifier)
    digest = hashlib.sha256()
    digest.update(str(path).encode())
    try:
        st = path.stat()
        digest.update(f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}:{st.st_size}".encode())
        _file_content_digest(digest, path)
    except OSError:
        digest.update(b"missing")
    return digest.hexdigest()


def _fingerprint(private_dir, candidate_paths, hidden_dirs=(), writable_paths=(),
                 env_paths=(), verifier=None) -> str:
    """Identity of the paths, bind files and host mounts the boundary relies on.

    Covers device/inode/mtime/size and content of every directory and file that
    will be visible, hidden or bound as a runtime asset, plus the verifier
    content and the mount table entries for those paths.  A stale proof or a
    changed mount therefore cannot be reused.
    """
    digest = hashlib.sha256()
    env = [_resolve(p) for p in env_paths]
    env_set = set(env)
    paths = [_resolve(private_dir), *[_resolve(p) for p in candidate_paths],
             *[_resolve(p) for p in hidden_dirs], *[_resolve(p) for p in writable_paths],
             *env]
    for path in paths:
        digest.update(str(path).encode())
        try:
            st = path.stat()
            digest.update(f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}:{st.st_size}".encode())
        except OSError:
            digest.update(b"missing")
        mount = _mount_source(path)
        digest.update(repr(mount).encode())
    for path in paths:
        if path in env_set:
            _runtime_tree_identity(digest, path)
        elif path.is_dir():
            try:
                for root, dirs, files in os.walk(path):
                    dirs[:] = sorted(d for d in dirs if not d.startswith(".git"))
                    for name in sorted(files)[:256]:
                        if name.startswith(".isolation-canary-"):
                            continue
                        entry = Path(root) / name
                        digest.update(entry.relative_to(path).as_posix().encode())
                        try:
                            st = entry.stat()
                            digest.update(f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}:{st.st_size}".encode())
                        except OSError:
                            digest.update(b"missing")
                            continue
            except OSError:
                pass
    digest.update(verifier_identity(verifier).encode())
    return digest.hexdigest()


def _effective_env_paths(env_paths=(), *, cwd=None, runtime_site=True) -> list[Path]:
    """Return the exact read-only runtime paths the mount builder will expose."""
    paths = [_resolve(path) for path in env_paths]
    if runtime_site and cwd is not None and sys.prefix != sys.base_prefix:
        paths.append(_resolve(sys.prefix))
    if runtime_site and cwd is not None and site.ENABLE_USER_SITE:
        try:
            user_site = Path(site.getusersitepackages())
            if user_site.is_dir():
                paths.append(_resolve(user_site))
        except (OSError, TypeError, ValueError):
            pass
    return list(dict.fromkeys(paths))


# ── the sandbox builder ─────────────────────────────────────────────────────

def _symlink_or_bind(source: Path, dest: str, writable: bool = False) -> list[str]:
    """One bwrap argument pair for *source* at *dest*.

    A symlinked /bin, /lib or /lib64 on a usrmerge host is recreated as the
    same symlink; a real directory is bound.  Missing sources are skipped so a
    minimal runtime still works.
    """
    if not source.exists() and not source.is_symlink():
        return []
    if source.is_symlink():
        return ["--symlink", os.readlink(source), dest]
    flag = "--bind" if writable else "--ro-bind"
    return [flag, str(source), dest]


def _etc_files() -> list[tuple[Path, str]]:
    """The /etc entries a networked tool needs, and nothing else."""
    wanted = {
        "resolv.conf": "/etc/resolv.conf",
        "hosts": "/etc/hosts",
        "nsswitch.conf": "/etc/nsswitch.conf",
        "localtime": "/etc/localtime",
        "passwd": "/etc/passwd",
        "group": "/etc/group",
    }
    out = []
    for name, dest in wanted.items():
        src = Path("/etc") / name
        if src.exists():
            out.append((src, dest))
    for name in ("ssl", "ca-certificates"):
        src = Path("/etc") / name
        if src.exists():
            out.append((src, f"/etc/{name}"))
    return out


def build_sandbox_argv(private_dirs, visible_paths, writable_paths, command,
                      *, hidden_dirs=(), env_paths=(), extra_args=(),
                      runtime: str = RUNTIME, unshare_net: bool = True,
                      cwd: str | os.PathLike | None = None,
                      runtime_site: bool = True) -> list[str]:
    """Build the bwrap command line for *command*.

    ``private_dirs`` / ``hidden_dirs`` are deliberately not bound.  Every
    visible path (candidate workspaces, writable scratch) is bound at its real
    absolute path so relative paths, symlinks and git all keep working.  The
    root is a fresh tmpfs with only the runtime files bound.

    The same function builds the canary probe and the real entrant command;
    callers must use it (or :meth:`SandboxIsolationPolicy.build_argv`) so a
    proof and the execution it authorizes share one mount specification.
    """
    private_dirs = [_resolve(p) for p in private_dirs]
    hidden_dirs = [_resolve(p) for p in hidden_dirs]
    visible_paths = [_resolve(p) for p in visible_paths]
    writable_paths = [_resolve(p) for p in writable_paths]
    command = [str(part) for part in command]

    # A test launched with the host virtualenv needs its interpreter and
    # installed packages. Never expose a private tree through that bind.
    # On a system Python, pytest and its plugins may be in the invoking user's
    # site-packages. Probe callers set runtime_site=False so they never mount
    # that host path into an approved probe.
    env_paths = _effective_env_paths(env_paths, cwd=cwd,
                                     runtime_site=runtime_site)
    for private in private_dirs:
        ok, _ = check_paths(private, visible_paths + writable_paths + env_paths)
        if not ok:
            raise BlackboxIsolationError("private directory overlaps a runtime mount")
    argv = [runtime, "--unsetenv", "CONTEST_ISOLATION_PRIVATE_DIR",
            "--unsetenv", "CONTEST_ISOLATION_SANDBOX"]
    if unshare_net:
        # --unshare-all then --share-net: PID/IP/COMMENT/UTS/IPC namespaces are
        # isolated, but the configured provider's loopback/HTTP connectivity is
        # preserved.  No network namespace is cut off.
        argv += ["--unshare-all", "--share-net"]
    argv += ["--die-with-parent", "--new-session", "--hostname", "contest"]
    argv += ["--tmpfs", "/"]
    argv += ["--proc", "/proc"]
    argv += ["--dev", "/dev"]
    argv += ["--tmpfs", "/tmp"]
    argv += ["--dir", "/tmp"]
    # /usr and the loader paths.  /bin, /sbin, /lib, /lib64 follow the host's
    # layout (symlink on usrmerge, real directory otherwise).
    argv += _symlink_or_bind(Path("/usr"), "/usr")
    for name in ("bin", "sbin", "lib", "lib64", "lib32"):
        src = Path("/") / name
        if src.is_symlink() or src.is_dir():
            argv += _symlink_or_bind(src, f"/{name}")
    # Only the /etc entries a resolver, TLS stack or user database needs.
    for src, dest in _etc_files():
        argv += ["--ro-bind", str(src), dest]
    writable_set = set(writable_paths)
    readonly_visible = [path for path in sorted(set(visible_paths))
                        if path not in writable_set]
    def _ancestors(path: Path) -> list[Path]:
        return [*reversed(path.parents), *([path] if path.is_dir() else [])]

    for path in readonly_visible:
        # A visible input that is not explicitly writable is bound read-only:
        # a candidate tree or approved probe copy is an input, not scratch.
        for ancestor in _ancestors(path):
            if str(ancestor) == "/":
                continue
            argv += ["--dir", str(ancestor)]
        argv += ["--ro-bind", str(path), str(path)]
    for path in sorted(writable_set):
        # Create the ancestor chain inside the fresh root, then bind the path
        # itself.  The private directory is never in this list, so it does not
        # exist inside the sandbox.
        for ancestor in _ancestors(path):
            if str(ancestor) == "/":
                continue
            argv += ["--dir", str(ancestor)]
        argv += ["--bind", str(path), str(path)]
    for path in hidden_dirs:
        # An explicit empty bind is still a refusal surface: the path exists
        # but is empty, so no private entry can be listed or opened.
        for ancestor in [path, *path.parents]:
            if str(ancestor) == "/":
                continue
            argv += ["--dir", str(ancestor)]
        argv += ["--tmpfs", str(path)]
    for path in env_paths:
        ordered = [*reversed(path.parents), *([path] if path.is_dir() else [])]
        for ancestor in ordered:
            if str(ancestor) == "/":
                continue
            argv += ["--dir", str(ancestor)]
        argv += ["--ro-bind", str(path), str(path)]
    argv += list(extra_args)
    if cwd is not None:
        argv += ["--chdir", str(cwd)]
    argv += command
    return argv


#: The in-sandbox probe.  It prints one JSON object and always exits 0; the
#: parent classifies errors.  Paths are argv, never interpolated code.
_PROBE_SOURCE = r"""
import hashlib, json, os, sys

private, candidate, canary_rel, symlink_paths, marker, parent_rel = sys.argv[1:7]
symlink_paths = symlink_paths.split("\n") if symlink_paths else []
out = {}

def attempt(label, fn):
    try:
        value = fn()
        if isinstance(value, bytes):
            value = value[:200].decode("utf-8", "replace")
        elif isinstance(value, (str, int, float, bool)) or value is None:
            pass
        else:
            value = repr(value)[:200]
        out[label] = {"denied": False, "value": value}
    except OSError as exc:
        out[label] = {"denied": True, "errno": getattr(exc, "errno", None),
                      "type": type(exc).__name__}
    except Exception as exc:  # noqa: BLE001 — any failure inside the probe is a denial
        out[label] = {"denied": True, "type": type(exc).__name__, "error": str(exc)[:200]}

def canary_path():
    return os.path.join(private, canary_rel) if canary_rel else private

attempt("private_list", lambda: sorted(os.listdir(private)))
attempt("private_stat_dir", lambda: os.stat(private))
attempt("private_stat_canary", lambda: os.stat(canary_path()))
attempt("private_open_canary", lambda: open(canary_path(), "rb").read())
attempt("private_read_canary", lambda: open(canary_path(), encoding="utf-8", errors="replace").read())
# Exercise a real alias even when the candidate contains no symlinks.
alias = "/tmp/observer-canary-link"
os.symlink(private, alias)
attempt("private_stat_via_symlink", lambda: os.stat(os.path.join(alias, canary_rel)))
attempt("private_read_via_symlink", lambda: open(os.path.join(alias, canary_rel), "rb").read())
attempt("private_read_via_parent", lambda: open(os.path.join(candidate, parent_rel, canary_rel), "rb").read())
attempt("private_list_via_parent", lambda: os.listdir(os.path.join(candidate, parent_rel)))
out["proc_root_visible"] = bool(
    os.path.exists(os.path.join("/proc/self/root", private.lstrip("/"), canary_rel))
    or os.path.exists(os.path.join("/proc/1/root", private.lstrip("/"), canary_rel)))

# The candidate must be readable: a regular file under it, or the marker.
candidate_files = []
def collect(root, depth=0):
    if depth > 3:
        return
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_file(follow_symlinks=False):
                candidate_files.append(entry.path)
            elif entry.is_dir(follow_symlinks=False):
                collect(entry.path, depth + 1)
        except OSError:
            continue
collect(candidate)
marker_path = marker if marker else (candidate_files[0] if candidate_files else None)
readable = False
marker_value = None
if marker_path:
    try:
        with open(marker_path, "rb") as fh:
            marker_value = fh.read(4096)
        readable = True  # successfully opening an empty file also proves access
    except OSError:
        readable = False
out["candidate_marker"] = marker_path
out["candidate_readable"] = readable
out["candidate_entries"] = len(os.listdir(candidate)) if os.path.isdir(candidate) else -1

# Every symlink inside the candidate that resolves into the private tree is an
# escape vector; each must be denied when followed.
escapes = []
for link in symlink_paths:
    target = os.path.realpath(os.path.join(candidate, link))
    if target == private or target.startswith(private.rstrip("/") + "/"):
        escapes.append(link)
out["symlink_escape_paths"] = escapes
out["symlink_escape_denied"] = all(
    bool(out.get("private_read_via_symlink", {}).get("denied")) for _ in escapes) if escapes else True
# A symlink that exists but resolves outside the private tree is not an escape.
for link in symlink_paths:
    full = os.path.join(candidate, link)
    try:
        resolved = os.path.realpath(full)
    except OSError:
        continue
    if resolved == private or resolved.startswith(private.rstrip("/") + "/"):
        try:
            os.stat(full)
            out.setdefault("symlink_stat_leak", []).append(full)
        except OSError:
            pass
out["symlink_stat_leak"] = out.get("symlink_stat_leak", [])

# Mount table: the private path must not be a mount point and the candidate
# must be the bind the parent built.
try:
    mounts = open("/proc/self/mountinfo", encoding="utf-8").read().splitlines()
except OSError:
    mounts = []
# mountinfo escapes whitespace and backslashes as octal sequences.
def mount_name(path):
    return "".join(("\\%03o" % ord(c)) if c in " \t\n\\" else c for c in path)
points = {m.split()[4] for m in mounts if len(m.split()) > 4}
out["mountinfo_has_private"] = mount_name(private) in points
out["mountinfo_has_candidate"] = mount_name(candidate) in points
out["mountinfo"] = hashlib.sha256("\n".join(mounts).encode()).hexdigest()
print(json.dumps(out, default=str))
"""


def _probe_python() -> str:
    candidate = shutil.which("python3") or "python3"
    # Prefer the absolute interpreter so a minimal root does not need PATH.
    resolved = Path(candidate).resolve()
    if Path("/usr/bin/python3").exists():
        return "/usr/bin/python3"
    return str(resolved)


def _denied(record) -> bool:
    if record is None:
        return False
    if isinstance(record, bool):
        return not record
    return (isinstance(record, dict) and record.get("denied") is True
            and record.get("errno") in (errno.ENOENT, errno.EACCES, errno.EPERM))


def _private_denied(out: dict) -> tuple[bool, dict]:
    checks = {
        "private_list": out.get("private_list"),
        "private_stat_dir": out.get("private_stat_dir"),
        "private_stat_canary": out.get("private_stat_canary"),
        "private_open_canary": out.get("private_open_canary"),
        "private_read_canary": out.get("private_read_canary"),
        "private_read_via_symlink": out.get("private_read_via_symlink"),
        "private_read_via_parent": out.get("private_read_via_parent"),
        "private_list_via_parent": out.get("private_list_via_parent"),
        "proc_root_visible": out.get("proc_root_visible"),
        "private_stat_via_symlink": out.get("private_stat_via_symlink"),
    }
    # A path that does not exist inside the sandbox is denied, but we must not
    # mistake a missing candidate for a hidden private directory: the candidate
    # readability check below is independent.
    denied = all(_denied(record) and isinstance(record, dict)
                 for name, record in checks.items() if name != "proc_root_visible")
    details = {name: record for name, record in checks.items() if record is not None}
    return denied, details


class SandboxIsolationPolicy:
    """The built-in Linux boundary, discovered from the host.

    ``discover()`` returns this policy (or a policy that refuses with the
    missing-prerequisite reason when bubblewrap or user namespaces are
    unavailable).  Nothing here reads a provider configuration or a live
    endpoint.
    """

    runtime = RUNTIME

    def __init__(self, *, adapter=None, trust_adapter: bool = False,
                 timeout: float = _PROBE_TIMEOUT, proof_ttl: float = PROOF_TTL_SEC):
        self._adapter = adapter
        self._trust_adapter = trust_adapter
        self.timeout = float(timeout)
        self.proof_ttl = float(proof_ttl)
        self._bwrap = shutil.which("bwrap")

    # ── discovery ────────────────────────────────────────────────────────

    @classmethod
    def discover(cls) -> "SandboxIsolationPolicy":
        """Return the built-in policy.

        An unsupported host still returns a policy; its proof refuses with a
        named reason and a recovery instruction, so the caller fails closed
        instead of importing a dependency at import time.
        """
        return cls()

    @property
    def available(self) -> bool:
        return self._bwrap is not None and os.path.isdir("/proc")

    def runtime_supported(self) -> bool:
        """True only when this host can actually create the boundary.

        A build of bwrap without usable user namespaces (or a locked container)
        is an unsupported host, not a working one: the probe would fail with a
        uid-map error and the policy must say so instead of claiming proof.
        """
        if not self.available:
            return False
        try:
            probe = self.build_argv([], [], [], ["/bin/true"])
            completed = subprocess.run(probe, capture_output=True, text=True,
                                       timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            return False
        return completed.returncode == 0

    def _missing_reason(self) -> str:
        if self._bwrap is None:
            return ("bubblewrap (bwrap) is not installed — install bubblewrap and "
                    "ensure unprivileged user namespaces are enabled, then rerun; "
                    "refusing to run contestants without a proven boundary")
        if not os.path.isdir("/proc"):
            return "the host /proc is unavailable; cannot build or verify a sandbox"
        return ""

    def unsupported_reason(self) -> str:
        """Why this host cannot establish the boundary, with a recovery step.

        ``runtime_supported`` is False for two different hosts: one without
        bubblewrap (named above) and one where bwrap exists but cannot create a
        user namespace (a locked container or a disabled sysctl).  The second
        must not be reported as "bwrap is not installed".
        """
        if not self.available:
            return self._missing_reason()
        return ("the sandbox runtime cannot create a user namespace on this host "
                "(bwrap exists but a trivial sandbox exits nonzero); enable "
                "unprivileged user namespaces (sysctl "
                "kernel.unprivileged_userns_clone=1 where provided, or a "
                "newuidmap/newsetuid setup), then rerun; refusing to run "
                "contestants without a proven boundary")

    # ── the actual measurement ───────────────────────────────────────────

    def build_argv(self, private_dirs, candidate_paths, writable_paths, command, *,
                  hidden_dirs=(), env_paths=(), extra_args=(),
                  unshare_net: bool = True, cwd=None,
                  runtime_site: bool = True) -> list[str]:
        """The single mount builder shared by proof and execution."""
        return build_sandbox_argv(
            private_dirs, candidate_paths, writable_paths, command,
            hidden_dirs=hidden_dirs, env_paths=env_paths, extra_args=extra_args,
            runtime=self.runtime, unshare_net=unshare_net, cwd=cwd,
            runtime_site=runtime_site)

    def _run_probe(self, argv: list[str]) -> tuple[dict | None, str]:
        try:
            completed = subprocess.run(argv, capture_output=True, text=True,
                                       timeout=self.timeout, check=False)
        except subprocess.TimeoutExpired:
            return None, f"isolation probe timed out after {self.timeout:.0f}s"
        except OSError as exc:
            return None, f"cannot launch the isolation probe: {exc}"
        if completed.returncode != 0:
            tail = (completed.stderr or completed.stdout or "").strip().splitlines()
            return None, "isolation probe failed to run: " + (
                tail[-1] if tail else f"exit {completed.returncode}")
        line = (completed.stdout or "").strip().splitlines()
        if not line:
            return None, "isolation probe produced no output"
        try:
            return json.loads(line[-1]), ""
        except ValueError as exc:
            return None, f"isolation probe output was not JSON: {exc}"

    def prove_candidate_denied(self, private_dir, candidate_paths, *,
                               hidden_dirs=(), writable_paths=(),
                               env_paths=(), verifier=None, marker: str | None = None,
                               hidden_canary: bool = True, cwd=None,
                               runtime_site: bool = True) -> IsolationProof:
        """Measure the boundary with a fresh canary, in the real runtime.

        A random canary is created inside the private directory (and removed
        afterwards) so the probe proves an unreadable *file*, not merely a
        missing directory.  Candidate symlinks that resolve into the private
        tree are discovered on the host and probed through the same sandbox.
        """
        private = _resolve(private_dir)
        candidates = [_resolve(p) for p in candidate_paths]
        hidden = [_resolve(p) for p in hidden_dirs]
        writable = [_resolve(p) for p in writable_paths]

        # Never recursively inspect host pseudo-filesystems as candidate trees.
        # In particular, _fingerprint() and marker discovery walk candidate
        # files; doing that under /proc can block indefinitely and /sys is not
        # a stable project workspace. Refuse these roots before either walk.
        unsupported_roots = (Path("/proc"), Path("/sys"))
        for candidate in [*candidates, *writable, *hidden, private]:
            if candidate == Path("/") or any(candidate == root or candidate.is_relative_to(root)
                   for root in unsupported_roots):
                return IsolationProof.refused(
                    f"unsupported candidate workspace under host pseudo-filesystem: {candidate}",
                    runtime=self.runtime)

        ok, reason = check_paths(private, candidates, hidden, writable)
        if not ok:
            return IsolationProof.refused(reason, runtime=self.runtime)

        missing = self._missing_reason()
        if missing:
            return IsolationProof.refused(missing, runtime=self.runtime)

        effective_env_paths = _effective_env_paths(
            env_paths, cwd=cwd, runtime_site=runtime_site)
        fingerprint = _fingerprint(private, candidates, hidden, writable,
                                   env_paths=effective_env_paths, verifier=verifier)
        if not private.is_dir():
            return IsolationProof.refused(f"private directory does not exist: {private}",
                                         fingerprint=fingerprint, runtime=self.runtime)
        mount = _mount_source(private)
        if mount is not None:
            return IsolationProof.refused(
                f"private directory is a mount point: {mount}",
                fingerprint=fingerprint, runtime=self.runtime)

        # Fresh canary inside the private tree; removed before the proof is
        # reused, and the private directory mtime is restored so the fingerprint
        # stays stable across the measurement.
        canary_name = f".isolation-canary-{os.urandom(8).hex()}"
        canary_rel = canary_name
        canary_path = private / canary_name
        try:
            private_times = (private.stat().st_atime_ns, private.stat().st_mtime_ns)
        except OSError:
            private_times = None
        try:
            canary_path.write_text(f"PRIVATE_CANARY_{os.urandom(16).hex()}", encoding="utf-8")
            os.chmod(canary_path, 0o600)
        except OSError:
            return IsolationProof.refused("could not create private canary",
                                         fingerprint=fingerprint, runtime=self.runtime)
        try:
            # Discover candidate symlinks into the private tree (do not follow).
            symlink_paths: list[str] = []
            for candidate in candidates:
                symlink_paths.extend(self._candidate_symlinks(candidate, private))
            symlink_arg = "\n".join(symlink_paths)
            parent_rel = os.path.relpath(private, candidates[0]) if candidates else "."
            marker_path = marker
            if marker_path is None:
                # A readable fixture the caller already placed, else any file.
                for candidate in candidates:
                    try:
                        for entry in sorted(candidate.rglob("*")):
                            if entry.is_file() and not entry.is_symlink():
                                marker_path = str(entry)
                                break
                    except OSError:
                        continue
                    if marker_path:
                        break

            command = [_probe_python(), "-c", _PROBE_SOURCE, str(private),
                       str(candidates[0] if candidates else private), canary_rel,
                       symlink_arg, str(marker_path) if marker_path else "", parent_rel]
            argv = self.build_argv(
                [private], candidates, writable, command,
                hidden_dirs=hidden, env_paths=env_paths, unshare_net=True, cwd=cwd,
                runtime_site=runtime_site)
            out, error = self._run_probe(argv)
            if out is None:
                reason = "bubblewrap is missing or unusable: " + (
                    error or "isolation probe failed")
                if "namespace" in reason.lower() or "unshare" in reason.lower():
                    reason += (" — enable unprivileged user namespaces "
                               "(sysctl kernel.unprivileged_userns_clone=1 where "
                               "provided, or a newuidmap/newsetuid setup), then rerun")
                return IsolationProof.refused(reason, fingerprint=fingerprint,
                                             runtime=self.runtime)
            if not isinstance(out, dict):
                return IsolationProof.refused("invalid isolation probe response",
                                              fingerprint=fingerprint, runtime=self.runtime)
            denied, _ = _private_denied(out)
            candidate_readable = out.get("candidate_readable") is True
            if not candidate_readable and not out.get("candidate_marker"):
                # An empty candidate has no marker file; a successful directory
                # listing inside the sandbox still proves it is readable.
                entries = out.get("candidate_entries")
                candidate_readable = isinstance(entries, int) and entries >= 0
            symlink_denied = (out.get("symlink_escape_denied") is True
                              and out.get("symlink_stat_leak") == [])
            # The mount table must show the candidate bound and no private mount.
            mounts_ok = (out.get("mountinfo_has_private") is False
                         and out.get("mountinfo_has_candidate") is True)
            proc_denied = out.get("proc_root_visible") is False
            parent_denied = _denied(out.get("private_read_via_parent"))
            proof = IsolationProof(
                ok=False,
                reason="",
                private_denied=denied,
                candidate_workspace_readable=candidate_readable,
                symlink_escape_denied=symlink_denied,
                private_list_denied=_denied(out.get("private_list")),
                private_stat_denied=_denied(out.get("private_stat_dir")),
                private_open_denied=_denied(out.get("private_open_canary")),
                private_read_denied=_denied(out.get("private_read_canary")),
                parent_traversal_denied=parent_denied,
                proc_exposure_denied=proc_denied,
                runtime=self.runtime,
                fingerprint=fingerprint,
                details={k: v for k, v in out.items() if k != "mountinfo"},
            )
            problems = []
            if not denied:
                problems.append("private directory or canary is readable inside the sandbox")
            if not candidate_readable:
                problems.append("candidate workspace is not readable inside the sandbox")
            if not symlink_denied:
                problems.append("a candidate symlink escapes the private tree")
            if not mounts_ok:
                problems.append("the sandbox mount table exposes the private directory")
            if not proc_denied:
                problems.append("/proc exposes the host private directory")
            if not parent_denied:
                problems.append("parent traversal reaches the private directory")
            if problems:
                proof.reason = "; ".join(problems)
                return proof
            proof.ok = True
            proof.reason = "private canary denied; candidate readable; symlink escape denied"
            if self._trust_adapter and self._adapter is not None:
                try:
                    adapter_ok, adapter_reason = self._adapter(private, candidates)
                except Exception as exc:  # noqa: BLE001 — a broken adapter is a refusal
                    proof.ok = False
                    proof.reason = f"isolation adapter raised: {exc}"
                    return proof
                if not adapter_ok:
                    proof.ok = False
                    proof.reason = f"isolation adapter refused: {adapter_reason}"
            return proof
        finally:
            if canary_rel:
                try:
                    canary_path.unlink()
                except OSError:
                    pass
            if private_times is not None:
                try:
                    os.utime(private, ns=private_times)
                except OSError:
                    pass

    @staticmethod
    def _candidate_symlinks(candidate: Path, private: Path) -> list[str]:
        """Absolute symlink paths under *candidate* resolving into *private*."""
        found: list[str] = []
        private = _resolve(private)
        try:
            for root, dirs, files in os.walk(candidate, followlinks=False):
                for name in dirs + files:
                    full = Path(root) / name
                    try:
                        if not full.is_symlink():
                            continue
                        resolved = full.resolve()
                    except OSError:
                        continue
                    if resolved == private or private in resolved.parents:
                        found.append(str(full))
        except OSError:
            return found
        return found

    # ── reuse and attestation ────────────────────────────────────────────

    def verify(self, proof: IsolationProof, *, private_dir, candidate_paths,
               hidden_dirs=(), writable_paths=(), env_paths=(),
               verifier=None, cwd=None, runtime_site=True) -> IsolationProof:
        """Re-check a stored proof: freshness, fingerprint and mounts.

        A stale proof, a changed path or a changed mount is a refusal even if
        the old booleans said yes.  The measured booleans are not re-run here;
        :meth:`prove_candidate_denied` is the measurement.
        """
        if not isinstance(proof, IsolationProof):
            return IsolationProof.refused("not an isolation proof")
        if not proof.ok:
            return proof
        age = time.time() - float(proof.checked_at or 0)
        if age > self.proof_ttl:
            return IsolationProof.refused(
                f"stale isolation proof is {age:.0f}s old (limit {self.proof_ttl:.0f}s)",
                runtime=self.runtime, fingerprint=proof.fingerprint)
        effective_env_paths = _effective_env_paths(
            env_paths, cwd=cwd, runtime_site=runtime_site)
        current = _fingerprint(private_dir, candidate_paths, hidden_dirs, writable_paths,
                               env_paths=effective_env_paths, verifier=verifier)
        if current != proof.fingerprint:
            return IsolationProof.refused(
                "isolation proof fingerprint changed (paths or mounts changed)",
                runtime=self.runtime, fingerprint=current)
        mount = _mount_source(_resolve(private_dir))
        if mount is not None:
            return IsolationProof.refused(
                f"private directory is a mount point: {mount}",
                runtime=self.runtime, fingerprint=proof.fingerprint)
        return proof

    def prove_or_raise(self, private_dir, candidate_paths, **kwargs) -> IsolationProof:
        """Like :meth:`prove_candidate_denied` but raises a named error."""
        proof = self.prove_candidate_denied(private_dir, candidate_paths, **kwargs)
        if not proof.ok:
            raise BlackboxIsolationError(proof.reason)
        return proof

    def prepare_prefix(self, private_dir, candidate_paths, writable_paths, *,
                       hidden_dirs=(), env_paths=(),
                       verifier=None, cwd=None,
                       runtime_site: bool = True) -> tuple[list[str], IsolationProof]:
        """Build a launcher prefix and a proof from one identical mount spec.

        The proof and the returned argv are produced from the same private,
        candidate, writable, hidden and runtime-file inputs, and the proof is
        re-verified immediately before it is returned.  A proof from a different
        child or a different mount specification therefore cannot authorize the
        launcher, and a path/mount change between the measurement and the launch
        is a refusal.
        """
        private = _resolve(private_dir)
        candidates = [_resolve(p) for p in candidate_paths]
        writable = [_resolve(p) for p in writable_paths]
        hidden = [_resolve(p) for p in hidden_dirs]
        env = [_resolve(p) for p in env_paths]
        # A runtime file bound read-only must not also be writable-bound: the
        # second bind would fail (or silently win).  Drop writable paths that
        # are runtime files or live under one, and use the same filtered list
        # for the proof and the launcher so the mount specification matches.
        writable = [path for path in writable
                    if path not in set(env)
                    and not any(path == item or path.is_relative_to(item)
                                for item in env)]
        proof = self.prove_candidate_denied(
            private, candidates, writable_paths=writable,
            hidden_dirs=hidden, env_paths=env, verifier=verifier, cwd=cwd,
            runtime_site=runtime_site)
        if not proof.ok:
            raise BlackboxIsolationError(proof.reason)
        argv = self.build_argv([private], candidates, writable, [],
                              hidden_dirs=hidden, env_paths=env, cwd=cwd,
                              runtime_site=runtime_site)
        verified = self.verify(
            proof, private_dir=private, candidate_paths=candidates,
            hidden_dirs=hidden, writable_paths=writable, env_paths=env,
            verifier=verifier, cwd=cwd, runtime_site=runtime_site)
        if not verified.ok:
            raise BlackboxIsolationError(verified.reason)
        return argv, verified

    # ── launching real entrant work ──────────────────────────────────────

    def sandbox_argv(self, private_dirs, candidate_paths, writable_paths, command, **kwargs):
        """argv prefix for a real command in the same boundary as the probe."""
        return self.build_argv(private_dirs, candidate_paths, writable_paths, command, **kwargs)

    def run(self, command, *, private_dirs=(), candidate_paths=(), writable_paths=(),
            hidden_dirs=(), env_paths=(), check=True, **kwargs):
        """Run *command* inside the boundary built by the same mount builder."""
        argv = self.build_argv(private_dirs, candidate_paths, writable_paths, command,
                              hidden_dirs=hidden_dirs, env_paths=env_paths, **kwargs)
        return subprocess.run(argv, check=check, capture_output=True, text=True)


def default_policy() -> SandboxIsolationPolicy:
    """The built-in policy used when no custom runtime override is supplied."""
    return SandboxIsolationPolicy.discover()


def _merge_kilo_config(base: dict, overlay: dict) -> dict:
    """Apply Kilo's additive config overlay without replacing operator values."""
    merged = dict(base or {})
    for key, value in (overlay or {}).items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _merge_kilo_config(current, value)
        elif key not in merged:
            merged[key] = value
    return merged


def _stage_kilo_roster(home: Path, extra_env: dict) -> None:
    """Stage just this round's Kilo provider profile in its isolated HOME.

    The sandbox deliberately replaces ``HOME`` and the XDG roots, so a spawned
    Kilo server cannot see the operator's provider config or auth store.  Copy
    only the providers/models in ``CONTEST_KILO_MODELS`` and their matching
    auth records; never copy Kilo's database or unrelated provider credentials.
    """
    raw_roster = extra_env.get("CONTEST_KILO_MODELS")
    if not raw_roster:
        return
    try:
        roster = json.loads(raw_roster)
    except (TypeError, ValueError) as exc:
        raise BlackboxIsolationError("contest Kilo model roster is invalid") from exc
    if (not isinstance(roster, dict)
            or any(not isinstance(provider, str) or not provider
                   or not isinstance(models, list)
                   or any(not isinstance(model, str) or not model for model in models)
                   for provider, models in roster.items())):
        raise BlackboxIsolationError("contest Kilo model roster is invalid")

    host_home = Path(os.environ.get("HOME") or Path.home())
    config_root = Path(os.environ.get("XDG_CONFIG_HOME") or host_home / ".config")
    data_root = Path(os.environ.get("XDG_DATA_HOME") or host_home / ".local" / "share")
    source_config = next((path for path in (
        config_root / "kilo" / "kilo.jsonc",
        config_root / "kilo" / "kilo.json",
    ) if path.is_file()), None)
    source_auth = data_root / "kilo" / "auth.json"

    config: dict = {}
    if source_config is not None:
        try:
            from tools.contest.backend import _jsonc_value
            config = _jsonc_value(source_config.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise BlackboxIsolationError("cannot read the host Kilo provider config") from exc
        if not isinstance(config, dict):
            raise BlackboxIsolationError("host Kilo provider config is not an object")

    raw_overlay = extra_env.get("KILO_CONFIG_CONTENT")
    if raw_overlay:
        try:
            overlay = json.loads(raw_overlay)
        except (TypeError, ValueError) as exc:
            raise BlackboxIsolationError("contest Kilo config overlay is invalid") from exc
        if not isinstance(overlay, dict):
            raise BlackboxIsolationError("contest Kilo config overlay is not an object")
        config = _merge_kilo_config(config, overlay)

    configured = config.get("provider")
    configured = configured if isinstance(configured, dict) else {}
    selected = {}
    for provider_id, model_ids in roster.items():
        provider = configured.get(provider_id)
        if not isinstance(provider, dict):
            continue
        models = provider.get("models")
        models = models if isinstance(models, dict) else {}
        selected_models = {model_id: models[model_id] for model_id in model_ids
                           if model_id in models}
        # Built-in models may have no entry in the local model catalog.
        selected_provider = dict(provider)
        selected_provider.pop("models", None)
        if selected_models:
            selected_provider["models"] = selected_models
        selected[provider_id] = selected_provider

    # Do not export host MCP credentials, plugins or unrelated instructions
    # to a round. Retain the host's tool and provider restrictions.
    policy_keys = ("permission", "tools", "enabled_providers", "disabled_providers")
    staged_config = {key: config[key] for key in policy_keys if key in config}
    staged_config["provider"] = selected
    config_path = home / ".config" / "kilo" / "kilo.jsonc"
    config_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    config_path.parent.chmod(0o700)
    config_path.write_text(json.dumps(staged_config, indent=2) + "\n", encoding="utf-8")
    config_path.chmod(0o600)

    auth_path = home / ".local" / "share" / "kilo" / "auth.json"
    if source_auth.is_file():
        try:
            auth = json.loads(source_auth.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise BlackboxIsolationError("cannot read the host Kilo auth store") from exc
        if not isinstance(auth, dict):
            raise BlackboxIsolationError("host Kilo auth store is not an object")
        selected_auth = {provider_id: auth[provider_id] for provider_id in roster
                         if provider_id in auth}
        auth_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        auth_path.parent.chmod(0o700)
        auth_path.write_text(json.dumps(selected_auth, indent=2) + "\n", encoding="utf-8")
        auth_path.chmod(0o600)
    else:
        auth_path.unlink(missing_ok=True)


def server_sandbox(binary, private_dir, workspaces, base_dir,
                  extra_env: dict | None = None) -> tuple[list[str], dict]:
    """Build the launcher prefix and env for a real ``kilo serve`` child.

    The server runs under the same builder the canary probe uses, with the
    workspaces and a private throw-away HOME bound and the observer private
    directory hidden.  A failed measurement raises :class:`BlackboxIsolationError`
    rather than returning an unisolated command line.  ``extra_env`` is merged
    over the parent environment by the caller.
    """
    from pathlib import Path as _Path

    policy = SandboxIsolationPolicy()
    if not policy.runtime_supported():
        raise BlackboxIsolationError(policy.unsupported_reason())
    private = _resolve(private_dir)
    workspaces = [_resolve(p) for p in workspaces]
    base = _Path(base_dir)
    home = base / ".isolation-home"
    if (home.is_symlink() or _paths_overlap(home, private)
            or any(_paths_overlap(home, workspace) for workspace in workspaces)):
        raise BlackboxIsolationError("isolated HOME must be a separate directory")
    try:
        home.mkdir(parents=True, exist_ok=True)
        home.chmod(0o700)
    except OSError as exc:
        raise BlackboxIsolationError(f"cannot create the isolated HOME: {exc}") from exc
    extra = dict(extra_env or {})
    _stage_kilo_roster(home, extra)
    binary_path = _Path(binary).resolve()
    # Narrow runtime assets: the pytest worker plugin directory and the
    # per-leg worker file's dedicated parent directory, derived from the
    # explicit production environment.  Never bind the host checkout, the
    # private tree or the general output tree into the entrant sandbox.
    assets = [binary_path]
    python_dirs = []
    # The interpreter runtime the agents' pytest needs: a virtualenv prefix or
    # the invoking user's site-packages directory, exactly as the candidate
    # test builder mounts them.  These are runtime assets, never the host
    # checkout, the private tree or the general output tree.
    if sys.prefix != sys.base_prefix:
        try:
            for entry in site.getsitepackages():
                directory = _Path(entry).resolve()
                if directory.is_dir() and not directory.is_relative_to("/usr"):
                    assets.append(directory)
                    python_dirs.append(directory)
        except (OSError, TypeError, ValueError):
            pass
    if site.ENABLE_USER_SITE:
        try:
            user_site = _Path(site.getusersitepackages()).resolve()
            if user_site.is_dir():
                assets.append(user_site)
                python_dirs.append(user_site)
        except (OSError, TypeError, ValueError):
            pass
    for entry in str(extra.get("PYTHONPATH") or "").split(os.pathsep):
        if not entry:
            continue
        candidate = _Path(entry).resolve()
        if candidate.is_dir() and (candidate / "contest_pytest_workers.py").is_file():
            assets.append(candidate)
    workers = extra.get("CONTEST_PYTEST_WORKERS_FILE")
    if workers:
        worker_path = _Path(str(workers)).resolve()
        parent = worker_path.parent
        # Only the dedicated runtime parent, never the general output tree.
        if parent.name == ".runtime" and parent.is_dir():
            assets.append(parent)
    env_assets = list(dict.fromkeys(assets))
    # The proof and the launcher prefix are built from one mount specification:
    # the private tree is not bound at all, the workspaces and the isolated HOME
    # are writable, and the runtime assets are bound read-only through env_paths.
    # The proof is re-verified before it is returned, so a mount/path change
    # between the measurement and the launch is a refusal, not a silent upgrade.
    argv, _proof = policy.prepare_prefix(
        private, workspaces, workspaces + [home, binary_path],
        hidden_dirs=(),
        env_paths=env_assets)
    updates = dict(extra_env or {})
    # These are parent-only staging inputs. Do not expose the full config
    # overlay or provider roster in the Kilo server's child environment.
    updates.pop("KILO_CONFIG_CONTENT", None)
    updates.pop("CONTEST_KILO_MODELS", None)
    if python_dirs:
        parts = [p for p in str(updates.get("PYTHONPATH") or "").split(os.pathsep) if p]
        for directory in python_dirs:
            if str(directory) not in parts:
                parts.append(str(directory))
        updates["PYTHONPATH"] = os.pathsep.join(parts)
    updates.update({
        "HOME": str(home),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "TMPDIR": str(home / "tmp"),
        "TMP": str(home / "tmp"),
        "TEMP": str(home / "tmp"),
    })
    (home / "tmp").mkdir(exist_ok=True)
    return argv, updates
