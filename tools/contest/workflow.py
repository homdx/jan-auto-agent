"""tools/contest/workflow.py — WORKFLOW-3: a durable target workflow.

The operator used to connect drafting, contest setup, the observer, rework and
the mechanical report by hand. This module is the workflow: one authoritative
JSON state per workflow under `<target>/contest-out/workflows/<id>/`, atomic
writes under a per-workflow lock, a target-wide number allocation, the ticket
draft/review/approval/publication path, the contest dispatch through an
injected runner, the single-pack observer hand-off, targeted rework hand-off,
and a mechanical report that never claims PASS without evidence.

Fail-open is the rule for everything the workflow does not own: an absent
collect model, a malformed config key or a broken artifact degrades to "no
collect data" and never raises into a run. A malformed *workflow record* is
different: it refuses advancement without overwriting trusted state.

Public surface::

    from tools.contest.workflow import (
        WorkflowDriver, WorkflowState, WorkflowError, EXIT_OK, EXIT_FAILED,
        EXIT_HOLD, sha256_text, now_utc,
    )

    driver = WorkflowDriver(target=repo, contest_runner=fake_runner)
    state = driver.start(brief="...")
    driver.status()
    exit_code = driver.resume(workflow_id, approve_ticket=digest, actor="op")
"""

from __future__ import annotations

import fcntl
import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from tools.contest import draft as draft_mod

__all__ = [
    "ALLOCATION_FILENAME",
    "EXIT_FAILED",
    "EXIT_HOLD",
    "EXIT_NO_READY",
    "EXIT_OK",
    "STATE_VERSION",
    "WorkflowDriver",
    "WorkflowError",
    "WorkflowState",
    "allocate_number",
    "load_workflow",
    "now_utc",
    "save_workflow",
    "sha256_file",
    "sha256_text",
]

#: The state schema version. A record with another version is refused, never
#: migrated implicitly.
STATE_VERSION = 1

#: Exit-code split. HOLD is a deliberate pause for an operator (approval, missing
#: prerequisite, stale evidence), not a failure of the workflow's own logic.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_HOLD = 2
EXIT_NO_READY = 2

#: The output area and the files that live in it.
OUT_DIRNAME = "contest-out"
WORKFLOWS_DIRNAME = "workflows"
STATE_FILENAME = "workflow.json"
LOCK_FILENAME = "workflow.lock"
ALLOCATION_FILENAME = ".allocation-reservations.json"
ALLOCATION_LOCK = ".allocation.lock"

#: Phases are stable strings; a report and the operator both read them.
PHASE_TARGET_SETUP = "target_setup_required"
PHASE_DRAFTING = "drafting"
PHASE_REVIEWING = "reviewing"
PHASE_TICKET_READY = "ticket_ready_for_user_review"
PHASE_TICKET_NEEDS_REVISION = "ticket_needs_revision"
PHASE_TICKET_COMMITTED = "ticket_committed"
PHASE_PACK_READY = "pack_ready_for_user_review"
PHASE_RUNNING = "running"
PHASE_HARVESTING = "harvesting"
PHASE_OBSERVING = "observing"
PHASE_REVIEWING_RESULTS = "reviewing_results"
PHASE_MECHANICAL = "mechanical"
PHASE_COMPLETE = "mechanical_complete"
PHASE_FAILED = "failed"
PHASE_ABORTED = "aborted"

#: The workflow id grammar: one path component, no traversal, bounded length.
_WORKFLOW_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_NUMBER_RE = re.compile(r"^\d+$")
_TICKET_NAME_RE = re.compile(r"^0*(\d+)-.*\.md$")


class WorkflowError(Exception):
    """A workflow refused an action. The message is the operator's next line."""


# ── hashing and time ────────────────────────────────────────────────────────


def sha256_text(text: str) -> str:
    """The SHA-256 of *text* as lowercase hex, UTF-8."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    """The SHA-256 of a file, or "" when it is absent or unreadable (fail-open)."""
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ""


def now_utc() -> str:
    """The current UTC time as an ISO-8601 string with a `Z` suffix."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ── locking and atomic writes ───────────────────────────────────────────────


@contextmanager
def _locked(path: Path, exclusive: bool = True):
    """Hold an advisory lock on *path* for the block.

    The lock file is created and left in place; the lock is advisory but every
    writer in this module takes it.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as handle:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(handle.fileno(), mode)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write *payload* as JSON: temp file in the same directory, fsync, replace.

    A reader never sees a half-written state. The temp file is removed on any
    failure; nothing outside *path*'s directory is touched.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                    dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_DIRECTORY)
        except OSError:
            dir_fd = None
        if dir_fd is not None:
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


# ── state ───────────────────────────────────────────────────────────────────


@dataclass
class WorkflowState:
    """The authoritative v1 workflow record.

    Every field the ticket lists is present in the JSON; optional fields are
    empty strings/empty mappings so a reader never has to guess.
    """

    version: int = STATE_VERSION
    workflow_id: str = ""
    target: str = ""
    target_common_dir: str = ""
    brief: str = ""
    brief_sha256: str = ""
    original_head: str = ""
    host_roster: str = ""
    drafter: dict = field(default_factory=dict)
    entrant: dict = field(default_factory=dict)
    ticket_number: Optional[int] = None
    ticket_path: Optional[str] = None
    ticket_workflow_id: Optional[str] = None
    ticket_blob_sha: Optional[str] = None
    ticket_sha256: Optional[str] = None
    ticket_commit_sha: Optional[str] = None
    user_review: dict = field(default_factory=dict)
    model_review: dict = field(default_factory=dict)
    approved_pack: Optional[str] = None
    approval_hashes: dict = field(default_factory=dict)
    contest: dict = field(default_factory=dict)
    target_profile: dict = field(default_factory=dict)
    entrants: dict = field(default_factory=dict)
    stages: dict = field(default_factory=dict)
    phase: str = PHASE_TARGET_SETUP
    created_at: str = ""
    updated_at: str = ""
    plan: dict = field(default_factory=dict)
    revisions: list = field(default_factory=list)
    reservations: dict = field(default_factory=dict)
    observer: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)

    # ── serialization ─────────────────────────────────────────────────────

    def to_dict(self) -> dict:
        """The JSON-safe record; unknown keys survive in `extra`."""
        data = {
            "version": self.version,
            "workflow_id": self.workflow_id,
            "target": self.target,
            "target_common_dir": self.target_common_dir,
            "brief": self.brief,
            "brief_sha256": self.brief_sha256,
            "original_head": self.original_head,
            "host_roster": self.host_roster,
            "drafter": self.drafter,
            "entrant": self.entrant,
            "ticket_number": self.ticket_number,
            "ticket_path": self.ticket_path,
            "ticket_workflow_id": self.ticket_workflow_id,
            "ticket_blob_sha": self.ticket_blob_sha,
            "ticket_sha256": self.ticket_sha256,
            "ticket_commit_sha": self.ticket_commit_sha,
            "user_review": self.user_review,
            "model_review": self.model_review,
            "approved_pack": self.approved_pack,
            "approval_hashes": self.approval_hashes,
            "contest": self.contest,
            "target_profile": self.target_profile,
            "entrants": self.entrants,
            "stages": self.stages,
            "phase": self.phase,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "plan": self.plan,
            "revisions": self.revisions,
            "reservations": self.reservations,
            "observer": self.observer,
        }
        for key, value in (self.extra or {}).items():
            data.setdefault("extra", {})[key] = value
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WorkflowState":
        """Rebuild a state, refusing an unknown or wrong schema version.

        A malformed record raises WorkflowError; callers that only need to show
        status catch it and print instead of raising into a run.
        """
        if not isinstance(data, Mapping):
            raise WorkflowError("workflow state is not a JSON object")
        version = data.get("version")
        if version != STATE_VERSION:
            raise WorkflowError(
                f"workflow state version {version!r} is not {STATE_VERSION}; "
                "refusing to read or migrate it")
        known = {
            "version", "workflow_id", "target", "target_common_dir", "brief",
            "brief_sha256", "original_head", "host_roster", "drafter", "entrant",
            "ticket_number", "ticket_path", "ticket_workflow_id", "ticket_blob_sha",
            "ticket_sha256",
            "ticket_commit_sha", "user_review", "model_review", "approved_pack",
            "approval_hashes", "contest", "target_profile", "entrants", "stages",
            "phase", "created_at", "updated_at", "plan", "revisions",
            "reservations", "observer",
        }
        unknown = set(data) - known - {"extra"}
        state = cls(
            version=STATE_VERSION,
            workflow_id=str(data.get("workflow_id") or ""),
            target=str(data.get("target") or ""),
            target_common_dir=str(data.get("target_common_dir") or ""),
            brief=str(data.get("brief") or ""),
            brief_sha256=str(data.get("brief_sha256") or ""),
            original_head=str(data.get("original_head") or ""),
            host_roster=str(data.get("host_roster") or ""),
            drafter=_mapping(data.get("drafter")),
            entrant=_mapping(data.get("entrant")),
            ticket_number=_optional_int(data.get("ticket_number")),
            ticket_path=_optional_str(data.get("ticket_path")),
            ticket_workflow_id=_optional_str(data.get("ticket_workflow_id")),
            ticket_blob_sha=_optional_str(data.get("ticket_blob_sha")),
            ticket_sha256=_optional_str(data.get("ticket_sha256")),
            ticket_commit_sha=_optional_str(data.get("ticket_commit_sha")),
            user_review=_mapping(data.get("user_review")),
            model_review=_mapping(data.get("model_review")),
            approved_pack=_optional_str(data.get("approved_pack")),
            approval_hashes=_mapping(data.get("approval_hashes")),
            contest=_mapping(data.get("contest")),
            target_profile=_mapping(data.get("target_profile")),
            entrants=_mapping(data.get("entrants")),
            stages=_mapping(data.get("stages")),
            phase=str(data.get("phase") or PHASE_TARGET_SETUP),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            plan=_mapping(data.get("plan")),
            revisions=list(data.get("revisions") or []),
            reservations=_mapping(data.get("reservations")),
            observer=_mapping(data.get("observer")),
        )
        state.extra = {key: value for key, value in data.get("extra", {}).items()
                       if isinstance(value, (dict, list, str, int, float, bool, type(None)))}
        if state.workflow_id and not _WORKFLOW_ID_RE.match(state.workflow_id):
            raise WorkflowError(f"unsafe workflow id {state.workflow_id!r}")
        if state.brief_sha256 and not _SHA256_RE.match(state.brief_sha256):
            raise WorkflowError("brief SHA-256 is not 64 hex characters")
        if unknown:
            # Unknown keys are preserved but do not invalidate the record.
            state.extra.setdefault("unknown_keys", sorted(unknown))
        return state

    def touch(self) -> None:
        """Stamp `updated_at`."""
        self.updated_at = now_utc()


def _mapping(value: Any) -> dict:
    return dict(value) if isinstance(value, Mapping) else {}


def _optional_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise WorkflowError(f"ticket_number is not an integer: {value!r}")


def _optional_str(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    return str(value)


def workflow_dir(target: Path | str, workflow_id: str) -> Path:
    """The private, host-only workflow directory."""
    return Path(target).resolve() / OUT_DIRNAME / WORKFLOWS_DIRNAME / workflow_id


def state_path(target: Path | str, workflow_id: str) -> Path:
    """`<target>/contest-out/workflows/<id>/workflow.json`."""
    return workflow_dir(target, workflow_id) / STATE_FILENAME


def lock_path(target: Path | str, workflow_id: str) -> Path:
    """The adjacent lock file."""
    return workflow_dir(target, workflow_id) / LOCK_FILENAME


def load_workflow(target: Path | str, workflow_id: str) -> Optional[WorkflowState]:
    """The saved state, or None when it does not exist.

    A malformed record raises WorkflowError so a caller can refuse advancement
    rather than silently reading a partial file; `try_load_workflow` is the
    fail-open form.
    """
    path = state_path(target, workflow_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkflowError(f"{path} is unreadable: {exc}") from exc
    return WorkflowState.from_dict(data)


def try_load_workflow(target: Path | str, workflow_id: str) -> Optional[WorkflowState]:
    """Fail-open load: None when absent or malformed (never raises)."""
    try:
        return load_workflow(target, workflow_id)
    except (WorkflowError, OSError):
        return None


def save_workflow(target: Path | str, state: WorkflowState, *,
                  touch: bool = True) -> Path:
    """Persist *state* atomically while holding the workflow lock."""
    if state.version != STATE_VERSION:
        raise WorkflowError(f"refusing to write state version {state.version}")
    state.workflow_id = _valid_workflow_id(state.workflow_id)
    if touch:
        state.touch()
    path = state_path(target, state.workflow_id)
    with _locked(lock_path(target, state.workflow_id)):
        _atomic_write_json(path, state.to_dict())
    return path


def _valid_workflow_id(workflow_id: str) -> str:
    if not isinstance(workflow_id, str) or not _WORKFLOW_ID_RE.match(workflow_id):
        raise WorkflowError(
            f"unsafe workflow id {workflow_id!r} — use letters, digits, '.', '_' "
            "and '-', starting with an alphanumeric character")
    return workflow_id


# ── number allocation ───────────────────────────────────────────────────────


def _read_reservations(target: Path) -> dict:
    path = Path(target).resolve() / OUT_DIRNAME / ALLOCATION_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "reservations": []}
    if not isinstance(data, dict) or not isinstance(data.get("reservations"), list):
        return {"version": 1, "reservations": []}
    return data


def _write_reservations(target: Path, data: Mapping[str, Any]) -> None:
    path = Path(target).resolve() / OUT_DIRNAME / ALLOCATION_FILENAME
    _atomic_write_json(path, data)


def _ticket_number_files(tasks_dir: Path, number: int) -> list:
    try:
        if not tasks_dir.is_dir():
            return []
        return [path for path in tasks_dir.glob("*.md")
                if (match := _TICKET_NAME_RE.match(path.name))
                and int(match.group(1)) == int(number)]
    except OSError:
        return []


def _branch_has_ticket(repo: Path, branch: str, number: int) -> bool:
    """Whether *branch* already commits a ticket with *number*."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "ls-tree", "-r", "--name-only", branch,
             "--", "epic-tasks"],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    return any((match := _TICKET_NAME_RE.match(name)) and int(match.group(1)) == number
               for name in proc.stdout.splitlines())


def allocate_number(target: Path | str, *, workflow_id: str, number: Optional[int] = None,
                    ticket_path: Optional[str] = None,
                    tasks_dir: Optional[Path | str] = None) -> tuple[int, str]:
    """Reserve a ticket number under the target-wide allocation lock.

    Returns ``(number, relative_ticket_path)``. The reservation is recorded so a
    second workflow cannot take the same number; live tickets on the intended
    branch are refused. For ``--ticket`` the number and tracked path are given
    and must be consistent. The input digest is the caller's business (the
    workflow pins the committed bytes separately).
    """
    target = Path(target).resolve()
    tasks = Path(tasks_dir) if tasks_dir is not None else target / "epic-tasks"
    lock = target / OUT_DIRNAME / ALLOCATION_LOCK
    with _locked(lock):
        data = _read_reservations(target)
        reservations = data.setdefault("reservations", [])
        reserved_numbers = {int(item.get("number")) for item in reservations
                            if isinstance(item, Mapping) and str(item.get("number", "")).isdigit()}
        if ticket_path is not None:
            path = Path(ticket_path)
            if path.is_absolute():
                try:
                    path = path.resolve().relative_to(target)
                except ValueError as exc:
                    raise WorkflowError(f"ticket {ticket_path} is outside {target}") from exc
            else:
                path = (target / path).resolve()
            match = _TICKET_NAME_RE.match(path.name)
            if match is None:
                raise WorkflowError(f"{ticket_path} is not an epic-tasks ticket file")
            number = int(match.group(1))
            if number in reserved_numbers:
                raise WorkflowError(f"ticket number {number} is reserved by another workflow")
            if _ticket_number_files(tasks, number):
                existing = _ticket_number_files(tasks, number)
                # A --ticket reservation is the existing path; anything else with
                # the same number is foreign and refused.
                if path not in {item.resolve() for item in existing}:
                    raise WorkflowError(
                        f"ticket number {number} is used by another file: "
                        + ", ".join(item.name for item in existing))
            reservations.append({
                "number": number, "workflow_id": workflow_id,
                "ticket_path": str(path), "created_at": now_utc(),
                "kind": "existing",
            })
            _write_reservations(target, data)
            return number, str(path)
        if number is not None:
            if not _NUMBER_RE.match(str(number)):
                raise WorkflowError(f"invalid ticket number {number!r}")
            number = int(number)
            if number in reserved_numbers:
                raise WorkflowError(f"ticket number {number} is reserved by another workflow")
            if _ticket_number_files(tasks, number):
                raise WorkflowError(
                    f"ticket number {number} is taken — {tasks}/{number:02d}-*.md exists")
        else:
            number = 1
            while number in reserved_numbers or _ticket_number_files(tasks, number):
                number += 1
        relative = f"epic-tasks/{number:02d}-{workflow_id}.md"
        reservations.append({
            "number": number, "workflow_id": workflow_id,
            "ticket_path": relative, "created_at": now_utc(), "kind": "new",
        })
        _write_reservations(target, data)
        return number, relative


def release_reservation(target: Path | str, workflow_id: str) -> None:
    """Drop a workflow's reservations (only when it never committed)."""
    target = Path(target).resolve()
    with _locked(target / OUT_DIRNAME / ALLOCATION_LOCK):
        data = _read_reservations(target)
        data["reservations"] = [
            item for item in data.get("reservations", [])
            if not (isinstance(item, Mapping) and item.get("workflow_id") == workflow_id)]
        _write_reservations(target, data)


# ── git, host and profile helpers ──────────────────────────────────────────


def git_out(repo: Path | str, *args: str, timeout: int = 60) -> Optional[str]:
    """`git -C repo args` stdout, or None when it fails. Never raises."""
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def git_ok(repo: Path | str, *args: str, timeout: int = 60) -> bool:
    return git_out(repo, *args, timeout=timeout) is not None


def _host_root(explicit: Optional[Path | str] = None) -> Path:
    """The genuine host checkout: the running one, never the target's CWD.

    Resolution: an explicit value, then `CONTEST_HOST_ROOT`, then the checkout
    that contains this module (the jan-auto-agent install), then a CWD that
    contains `tools/contest/cli.py`. The target is never inferred to be the
    host from its own directory.
    """
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("CONTEST_HOST_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    here = Path(__file__).resolve()
    for candidate in [here.parents[2], *here.parents[:3]]:
        if (candidate / "tools" / "contest" / "cli.py").is_file():
            return candidate.resolve()
    cwd = Path.cwd().resolve()
    if (cwd / "tools" / "contest" / "cli.py").is_file():
        return cwd
    return here.parents[2] if (here.parents[2] / "tools" / "contest" / "cli.py").is_file() else cwd


def git_show(repo: Path | str, rev: str) -> Optional[str]:
    """Raw file content at *rev* (no strip), or None when it cannot be read."""
    try:
        proc = subprocess.run(["git", "-C", str(repo), "show", rev],
                             capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def _is_git_repo(repo: Path) -> bool:
    return git_ok(repo, "rev-parse", "--git-dir") is not None


def _target_common_dir(repo: Path) -> str:
    out = git_out(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return os.path.realpath(out) if out else ""


def _resolve_roster(driver: "WorkflowDriver") -> Optional[Any]:
    """The host roster, or None when none is configured (fail-open)."""
    if driver.roster is not None:
        raw = driver.roster
    else:
        candidate = driver.host_root / "contest.ini"
        raw = str(candidate) if candidate.is_file() else None
    if raw is None:
        return None
    try:
        from tools.contest.roster import load_roster, RosterError
        return load_roster(raw)
    except Exception:  # noqa: BLE001 — a broken roster degrades to no models
        return None


def _draft_callables(driver: "WorkflowDriver", no_review: bool = False):
    """The drafter/reviewer callables from the host roster, or a named refusal."""
    config = _resolve_roster(driver)
    if config is None:
        raise WorkflowError(
            "no host roster — pass --roster PATH or keep contest.ini beside the host; "
            "the workflow will not invent model settings")
    try:
        from tools.contest.cli import DraftSetupError, draft_callables
        return draft_callables(config, no_review=no_review)
    except DraftSetupError as exc:
        raise WorkflowError(str(exc)) from exc


def _profile_for(driver: "WorkflowDriver", repo: Path, base: str) -> Any:
    """Load the target profile with the trusted host path threaded through."""
    from tools.contest.target_profile import (BUILTIN_MODE, LEGACY_MODE,
                                             TargetConfigError,
                                             load_target_profile)
    try:
        profile = load_target_profile(
            repo, base, host_repo=driver.host_root,
            external=(repo != driver.host_root))
    except TargetConfigError as exc:
        raise WorkflowError(f"target profile refused: {exc}") from exc
    if profile.mode == LEGACY_MODE:
        raise WorkflowError(
            f"{repo}@{base} has no committed contest-target.json and is external: "
            "an external target must load PROFILE before any model call or dispatch. "
            f"Commit a valid contest-target.json at {base} and resume.")
    if profile.mode == BUILTIN_MODE and repo != driver.host_root:
        raise WorkflowError(
            f"refusing to synthesize a target profile from host defaults: "
            f"{repo} is external but resolved BUILTIN_DEFAULTS")
    return profile


# ── the driver ──────────────────────────────────────────────────────────────


class WorkflowDriver:
    """One workflow driver for one target.

    The constructor is deliberately forgiving so the CLI, the REPL and tests can
    all drive it: *target* is the repository, *contest_runner* replaces the real
    `cmd_run` (a callable receiving the parsed run arguments and argv), *llm_call*
    and *review_call* replace the host roster's models, and *host_root* overrides
    the running checkout. Every method mutates the authoritative state atomically
    and returns it; command wrappers print and map outcomes to exit codes.
    """

    def __init__(
        self,
        target: Optional[Path | str] = None,
        *,
        contest_runner: Optional[Callable[..., int]] = None,
        roster: Optional[str | Path] = None,
        config: Optional[str | Path] = None,
        config_path: Optional[str | Path] = None,
        observer_dir: Optional[str | Path] = None,
        isolation_check: Optional[str | Path] = None,
        contract: Optional[str | Path] = None,
        llm_call: Optional[Callable[[str], str]] = None,
        review_call: Optional[Callable[[str], str]] = None,
        host_root: Optional[Path | str] = None,
        workflow_id: Optional[str] = None,
        draft_kwargs: Optional[Mapping[str, Any]] = None,
        auto_config_path: Optional[str | Path] = None,
        observer_runner: Optional[Callable[..., Any]] = None,
        observer_budget: int = 600,
        logger: Any = None,
        **kwargs: Any,
    ):
        self.target = Path(target).expanduser().resolve() if target else Path.cwd().resolve()
        if not self.target.is_dir():
            raise WorkflowError(f"--target {self.target} is not a directory")
        self.host_root = _host_root(host_root)
        self.contest_runner = contest_runner
        self.roster = str(roster) if roster is not None else None
        self.config_path = str(config_path or config or "") or None
        self.observer_dir = (Path(observer_dir).expanduser().resolve()
                            if observer_dir is not None else None)
        self.isolation_check = str(isolation_check) if isolation_check is not None else None
        self.contract = str(contract) if contract is not None else None
        self.llm_call = llm_call
        self.review_call = review_call
        self.workflow_id_override = workflow_id
        self.draft_kwargs = dict(draft_kwargs or {})
        self.auto_config_path = str(auto_config_path or "") or None
        self.observer_runner = observer_runner
        self.observer_budget = max(1, int(observer_budget))
        self.logger = logger
        # Accept a few common aliases from callers that name the constructor
        # arguments differently; they are all the same settings.
        if "host" in kwargs:
            self.host_root = _host_root(kwargs.get("host"))
        if "config_ini" in kwargs and self.config_path is None:
            self.config_path = str(kwargs["config_ini"])
        if "roster_path" in kwargs and self.roster is None:
            self.roster = str(kwargs["roster_path"])

    # ── small helpers ────────────────────────────────────────────────────

    def _cfg(self, section: str, option: str, fallback: str = "") -> str:
        """A config value from the host roster/agents.ini, fail-open."""
        import configparser
        candidates = []
        if self.config_path:
            candidates.append(self.config_path)
        if self.roster:
            candidates.append(self.roster)
        candidates.append(str(self.host_root / "agents.ini"))
        for path in candidates:
            if not path or not Path(path).is_file():
                continue
            parser = configparser.ConfigParser()
            try:
                parser.read(path, encoding="utf-8")
            except OSError:
                continue
            if parser.has_section(section) and parser.has_option(section, option):
                return parser.get(section, option)
        return fallback

    def _int(self, section: str, option: str, fallback: int) -> int:
        try:
            return max(0, int(self._cfg(section, option, str(fallback))))
        except (TypeError, ValueError):
            return fallback

    def _state(self, workflow_id: Optional[str] = None) -> WorkflowState:
        workflow_id = workflow_id or self.workflow_id_override
        if not workflow_id:
            raise WorkflowError("a workflow id is required")
        state = try_load_workflow(self.target, workflow_id)
        if state is None:
            raise WorkflowError(f"no workflow state for {workflow_id!r} under "
                                f"{state_path(self.target, workflow_id)}")
        return state

    def _save(self, state: WorkflowState) -> None:
        save_workflow(self.target, state)

    def _print_state(self, state: WorkflowState, *, json: bool = False) -> None:
        if json:
            print(json.dumps(state.to_dict(), indent=2, sort_keys=True))
            return
        print(f"workflow {state.workflow_id}")
        print(f"  phase: {state.phase}")
        print(f"  target: {state.target}")
        if state.ticket_number is not None:
            print(f"  ticket: {state.ticket_path} (#{state.ticket_number}) "
                  f"blob={state.ticket_blob_sha or '?'}")
        if state.ticket_commit_sha:
            print(f"  commit: {state.ticket_commit_sha}")
        contest = state.contest or {}
        if contest.get("round") is not None:
            print(f"  contest: round={contest.get('round')} base={contest.get('base_sha')} "
                  f"out={contest.get('output')}")
        profile = state.target_profile or {}
        if profile.get("mode"):
            print(f"  profile: {profile.get('mode')} sha={profile.get('sha256', '')[:12]}")
        if state.plan:
            print(f"  plan: task={state.plan.get('task_id')} "
                  f"digest={str(state.plan.get('digest', ''))[:12]}")

    # ── start ────────────────────────────────────────────────────────────

    def start(
        self,
        brief: Optional[str] = None,
        ticket: Optional[str | Path] = None,
        plan: Optional[str | Path] = None,
        task: Optional[str] = None,
        *,
        workflow_id: Optional[str] = None,
        approve_actor: Optional[str] = None,
        allow_queued: bool = False,
        **kwargs: Any,
    ) -> WorkflowState:
        """Start a workflow from exactly one of `--brief`, `--ticket`, or plan+task.

        Exactly one input is required; invalid combinations are refused before
        any write. The new state is created at the workflow directory with
        phase `target_setup_required` until the host/target preflight passes.
        """
        inputs = [bool(brief), bool(ticket), bool(plan) or bool(task)]
        if sum(inputs) != 1:
            raise WorkflowError(
                "workflow start needs exactly one of --brief, --ticket, or the pair "
                "--plan and --task (got "
                + ("--brief" if brief else "") + (" --ticket" if ticket else "")
                + (" --plan/--task" if plan or task else "") + ")")
        if plan and not task:
            raise WorkflowError("workflow start --plan needs --task TASK_ID")
        if task and not plan:
            raise WorkflowError("workflow start --task needs --plan PATH")

        workflow_id = _valid_workflow_id(workflow_id or self.workflow_id_override
                                        or self._new_workflow_id())
        existing_path = state_path(self.target, workflow_id)
        if existing_path.is_file():
            try:
                existing = load_workflow(self.target, workflow_id)
            except WorkflowError as exc:
                # A malformed record is refused, never overwritten by a new start.
                raise WorkflowError(
                    f"refusing to start over a malformed workflow record: {exc}")
            if existing is not None:
                raise WorkflowError(f"a workflow {workflow_id!r} already exists; "
                                    "refusing a duplicate start")

        state = WorkflowState(
            workflow_id=workflow_id,
            target=str(self.target),
            target_common_dir=_target_common_dir(self.target) or "",
            brief="",
            brief_sha256="",
            original_head=git_out(self.target, "rev-parse", "HEAD") or "",
            host_roster=self.roster or "",
            drafter={},
            entrant={},
            phase=PHASE_TARGET_SETUP,
            created_at=now_utc(),
            updated_at=now_utc(),
        )
        # Persist the allocation skeleton before any model work so a crash leaves
        # an owned reservation, never a duplicate number.
        if ticket is not None:
            ticket_rel = self._ticket_relative(ticket)
            parts = Path(ticket_rel).parts
            if not parts or parts[0] != "epic-tasks" or len(parts) < 2:
                raise WorkflowError(
                    f"--ticket must be a ticket under epic-tasks/ (got {ticket_rel}); "
                    "output paths are not ticket inputs")
            if not _TICKET_NAME_RE.match(Path(ticket_rel).name):
                raise WorkflowError(f"--ticket {ticket_rel} is not an epic-tasks ticket file")
            number, _reserved_path = allocate_number(
                self.target, workflow_id=workflow_id, ticket_path=ticket_rel,
                tasks_dir=self.target / "epic-tasks")
            state.ticket_number = number
            # Keep the state's ticket path relative to the target, as the
            # reservation and the Git refs expect.
            state.ticket_path = ticket_rel
            state.ticket_workflow_id = workflow_id
            state.brief = self._ticket_text(self.target, ticket_rel)
            state.brief_sha256 = sha256_text(state.brief)
        else:
            plan_record = None
            if plan is not None:
                try:
                    plan_record = self._prepare_plan(plan, task, state)
                except WorkflowError as exc:
                    # Hold before any model call, with the next action in the
                    # state and the console; the reservation is kept for resume.
                    state.phase = PHASE_TARGET_SETUP
                    state.extra["target_setup_error"] = str(exc)
                    self._save(state)
                    print(f"workflow {workflow_id}: {exc}", file=os.sys.stderr)
                    return state
            number, reserved_path = allocate_number(
                self.target, workflow_id=workflow_id, tasks_dir=self.target / "epic-tasks")
            state.ticket_number = number
            state.ticket_path = reserved_path
            state.ticket_workflow_id = workflow_id
            if plan_record is not None:
                state.plan = plan_record
                state.brief = str(plan_record.get("brief") or "")
                state.brief_sha256 = str(plan_record.get("brief_sha256") or sha256_text(state.brief))
            else:
                state.brief = (brief or "").strip()
                state.brief_sha256 = sha256_text(state.brief)
        state.extra["input_kind"] = ("ticket" if ticket is not None
                                    else "plan" if plan is not None else "brief")
        self._save(state)

        try:
            self._run_start(state, allow_queued=allow_queued)
        except WorkflowError as exc:
            # A hold is a returned state, not an exception: the workflow keeps
            # its reservation and record so a fixed prerequisite can resume.
            print(f"workflow {workflow_id}: {exc}", file=os.sys.stderr)
        return state

    def _new_workflow_id(self) -> str:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        return f"wf-{stamp}-{os.getpid()}"

    def _ticket_relative(self, ticket: str | Path) -> str:
        path = Path(ticket).expanduser()
        if not path.is_absolute():
            path = self.target / path
        try:
            relative = path.resolve().relative_to(self.target.resolve())
        except ValueError as exc:
            raise WorkflowError(f"ticket {ticket} is outside {self.target}") from exc
        return relative.as_posix()

    def _ticket_text(self, repo: Path, relative: str) -> str:
        path = repo / relative
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise WorkflowError(f"cannot read ticket {relative}: {exc}") from exc

    def _prepare_plan(self, plan: str | Path, task: str, state: WorkflowState) -> dict:
        """Prepare one Auto plan task, holding on any missing/stale evidence."""
        plan_path = Path(plan).expanduser()
        if not plan_path.is_absolute():
            plan_path = self.target / plan_path
        config_path = self.auto_config_path or self.config_path or str(self.host_root / "agents.ini")
        try:
            import configparser
            parser = configparser.ConfigParser()
            if Path(config_path).is_file():
                parser.read(config_path, encoding="utf-8")
            else:
                parser.read_string("")
            from tools.contest import plan_input
            result = plan_input.prepare_plan_task(
                self.target, git_out(self.target, "rev-parse", "HEAD") or "HEAD",
                plan_path, task, parser, config_path=config_path,
            )
        except Exception as exc:  # noqa: BLE001 — fail-open to a named hold
            raise WorkflowError(
                f"workflow start: plan {plan_path} task {task} is unavailable: {exc}. "
                "Prepare the plan with `python3 main.py --base <target> --auto "
                "'GOAL' --dry-run` and check it with `plan-check --task TASK_ID`.")
        if not result.ok:
            reason = result.refusal.reason if result.refusal is not None else "not verified"
            raise WorkflowError(
                f"workflow start: plan task {task} is not ready ({reason}). "
                "Hold before any model call; fix the plan and start again.")
        evidence = result.evidence
        if evidence is None or evidence.gate1_outcome != "confirmed":
            raise WorkflowError(
                f"workflow start: plan task {task} lacks confirmed Gate 1 evidence; "
                "hold before any model call")
        brief = "\n".join(
            part for part in (
                str(evidence.goal or "").strip(),
                f"Task {evidence.task_id}: {evidence.title}",
                str(evidence.instruction or "").strip(),
                f"Acceptance check:\n{str(evidence.acceptance_check or '').strip()}",
            ) if part
        ) or f"Task {evidence.task_id}: {evidence.title}"
        record = {
            "task_id": evidence.task_id,
            "title": evidence.title,
            "plan_path": str(plan_path),
            "plan_sha256": sha256_file(plan_path),
            "brief": brief,
            "brief_sha256": sha256_text(brief),
            "evidence": _jsonable(evidence),
            "evidence_sha256": sha256_text(json.dumps(_jsonable(evidence), sort_keys=True)),
            "source_sha": git_out(self.target, "rev-parse", "HEAD") or "",
            "created_at": now_utc(),
        }
        return record

    def _run_start(self, state: WorkflowState, *, allow_queued: bool = False) -> None:
        """The start path after the allocation is persisted."""
        # 1. Host/target preflight before any model call.
        if not _is_git_repo(self.target):
            raise WorkflowError(f"{self.target} is not a git repository")
        base = git_out(self.target, "rev-parse", "HEAD") or ""
        if not base:
            raise WorkflowError(f"{self.target} has no HEAD commit")
        state.original_head = base
        state.target_common_dir = _target_common_dir(self.target) or state.target_common_dir
        if state.extra.get("input_kind") == "ticket" and state.ticket_path:
            rel = state.ticket_path
            if not git_ok(self.target, "cat-file", "-e", f"HEAD:{rel}"):
                raise WorkflowError(
                    f"ticket {rel} is not tracked at {base}; --ticket selects an "
                    "already committed target ticket")
            blob = git_out(self.target, "rev-parse", f"HEAD:{rel}")
            state.ticket_blob_sha = blob
            # The input is the committed ticket, not a dirty working-tree copy:
            # read the bytes at the source commit, pin their digest, and make
            # the journaled path match them before reviewing.
            committed = git_show(self.target, f"HEAD:{rel}")
            if committed is None:
                raise WorkflowError(f"cannot read {rel} at {base}")
            state.brief = committed
            state.brief_sha256 = sha256_text(state.brief)
            state.ticket_sha256 = sha256_text(committed)
            if _read_text(self.target / rel) != committed:
                self._write_ticket_bytes(state, committed)
        try:
            profile = _profile_for(self, self.target, base)
        except WorkflowError as exc:
            state.phase = PHASE_TARGET_SETUP
            state.extra["target_setup_error"] = str(exc)
            self._save(state)
            raise
        state.target_profile = {
            "mode": profile.mode,
            "sha256": profile.sha256,
            "path": profile.path,
            "test_roots": list(profile.test_roots or ()),
            "full_test_command": list(profile.full_test_command or ()),
        }
        # 2. Draft (or, for --ticket, review the committed ticket above).
        if state.extra.get("input_kind") != "ticket":
            # 3. Draft. Missing collect data is advisory and produces no collect
            #    run; the draft still proceeds from the brief/plan evidence.
            llm_call, review_call = self._resolve_models(allow_queued=allow_queued)
            state.drafter = self._identity(llm_call, "drafter")
            state.entrant = self._identity(review_call, "reviewer")
            state.phase = PHASE_DRAFTING
            self._save(state)
            result = draft_mod.draft_ticket(
                state.brief,
                repo=self.target,
                llm_call=llm_call,
                config=_resolve_roster(self),
                round_no=state.ticket_number,
                out=self.target / state.ticket_path,
                workflow_id=state.workflow_id,
                brief_sha256=state.brief_sha256,
                workflow_mode=True,
                exempt_path=state.ticket_path,
                review_call=review_call,
                **self.draft_kwargs,
            )
            if result.rejected or result.path is None:
                state.phase = PHASE_TICKET_NEEDS_REVISION
                state.model_review = {"ok": False, "problems": list(result.problems)}
                state.stages["draft"] = {"status": "FAIL", "problems": list(result.problems)}
                self._save(state)
                raise WorkflowError(
                    "the ticket draft did not pass lint/review: "
                    + "; ".join(str(item) for item in result.problems[:5]))
            state.stages["draft"] = {"status": "PASS", "path": str(result.path)}
            # The drafted bytes are what gets reviewed; a queued draft is opened
            # and re-reviewed only after it passes, never before.
            current = _read_text(result.path)
            state.ticket_sha256 = sha256_text(current)
            state.ticket_blob_sha = _git_blob(self.target, state.ticket_path, current)
            self._save(state)
            self._finalize_for_approval(state, current)
            return

        # A `--ticket` workflow still needs the independent review and user
        # approval; it never launches a queued or unreviewed ticket.
        llm_call, review_call = self._resolve_models(allow_queued=allow_queued)
        state.drafter = self._identity(llm_call, "drafter")
        state.entrant = self._identity(review_call, "reviewer")
        text = self._ticket_text(self.target, state.ticket_path)
        if _is_queued(text):
            # Keep the original bytes and route through the revision/review phase.
            state.phase = PHASE_TICKET_NEEDS_REVISION
            state.stages["ticket_input"] = {"status": "QUEUED", "path": state.ticket_path}
            state.revisions.append({
                "revision": 1, "path": state.ticket_path, "status": "queued",
                "base_blob_sha": state.ticket_blob_sha,
                "created_at": now_utc(), "reason": "queued ticket routed to review",
            })
            self._save(state)
            self._revise_ticket(state, reason="queued ticket routed to review",
                                allow_queued=True)
            return
        # An open ticket gets the same final review/approval path.
        state.phase = PHASE_REVIEWING
        self._save(state)
        try:
            self._review_ticket(state, text, brief=state.brief)
        except WorkflowError:
            return
        state.ticket_sha256 = sha256_text(text)
        state.ticket_blob_sha = _git_blob(self.target, state.ticket_path, text)
        state.phase = PHASE_TICKET_READY
        state.stages["final_review"] = {"status": "PASS", "digest": state.ticket_sha256}
        state.stages["approval"] = {"status": "PENDING", "digest": state.ticket_sha256}
        self._save(state)
        self._print_ready(state)
        return

    def _resolve_models(self, *, allow_queued: bool = False):
        """(drafter, reviewer) callables, injected or from the host roster."""
        if self.llm_call is not None and self.review_call is not None:
            return self.llm_call, self.review_call
        llm_call, review_call = _draft_callables(self, no_review=not allow_queued and False)
        if self.llm_call is not None:
            llm_call = self.llm_call
        if self.review_call is not None:
            review_call = self.review_call
        return llm_call, review_call

    @staticmethod
    def _identity(call: Optional[Callable], kind: str) -> dict:
        """The secret-free model identity an approval/audit records.

        A callable has no endpoint, so only its kind and a digest of the callable
        are recorded; a real roster config records its provider/model when it can
        be read without leaking the key.
        """
        identity: dict = {"kind": kind, "type": "callable"}
        if call is not None:
            identity["callable"] = getattr(call, "__qualname__", repr(call))[:200]
            try:
                identity["digest"] = sha256_text(repr(call))
            except Exception:  # noqa: BLE001
                pass
        return identity

    def _print_ready(self, state: WorkflowState) -> None:
        path = self.target / (state.ticket_path or "")
        print(f"workflow {state.workflow_id}: ticket ready for review")
        print(f"  ticket: {state.ticket_path}")
        if path.is_file():
            print(f"  sha256: {sha256_file(path)}")
        print("  review: independent; approve with "
              f"`workflow resume --id {state.workflow_id} "
              f"--approve-ticket <digest> --actor NAME`")
        print("  status: read-only; `workflow status --target %s --id %s`"
              % (self.target, state.workflow_id))


# ── ticket helpers ─────────────────────────────────────────────────────────


def _is_queued(text: str) -> bool:
    """Whether the ticket's Status is `queued`."""
    return re.search(r"^\*\*Status:\*\*\s*queued\b", text or "",
                    re.IGNORECASE | re.MULTILINE) is not None


def _set_status(text: str, status: str) -> str:
    """Set the ticket's `**Status:**` line, creating it when absent."""
    if re.search(r"^\*\*Status:\*\*", text, re.IGNORECASE | re.MULTILINE):
        return re.sub(r"^\*\*Status:\*\*.*$",
                      f"**Status:** {status}", text,
                      count=1, flags=re.IGNORECASE | re.MULTILINE)
    return "**Status:** " + status + "\n\n" + text


def _jsonable(value: Any) -> Any:
    """A JSON-safe copy of a dataclass/mapping/scalar, fail-open."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            return _jsonable(value.to_dict())
        except Exception:  # noqa: BLE001
            pass
    if hasattr(value, "__dataclass_fields__"):
        try:
            from dataclasses import asdict
            return _jsonable(asdict(value))
        except Exception:  # noqa: BLE001
            pass
    return str(value)


def _model_binding(call: Optional[Callable], kind: str) -> dict:
    """The secret-free identity of a model callable, for review binding."""
    binding = {"kind": kind, "type": "callable"}
    if call is None:
        return binding
    binding["module"] = getattr(getattr(call, "__module__", ""), "__str__", lambda: "")() \
        if isinstance(getattr(call, "__module__", None), module_type) else getattr(call, "__module__", "")
    binding["qualname"] = getattr(call, "__qualname__", repr(call))[:300]
    try:
        binding["digest"] = sha256_text(
            f"{kind}:{binding.get('module')}:{binding.get('qualname')}")
    except Exception:  # noqa: BLE001
        pass
    return binding


module_type = type(__import__("types").module_type) if False else type(None)


def _read_text(path: Path | str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def _review_ticket(self: "WorkflowDriver", state: WorkflowState, text: str,
                   *, brief: Optional[str] = None) -> None:
    """Run the independent review on *text* and record its binding.

    Raises WorkflowError when the review refuses or does not record the
    public-behavior decision. On success `state.model_review` carries the
    digest, decision and acceptance mapping.
    """
    review_call = self._resolve_models()[1]
    review_text = brief if brief is not None else (state.brief or text)
    workflow_block = {
        "workflow_id": state.workflow_id,
        "brief_sha256": state.brief_sha256,
        "acceptance_map": draft_mod.parse_acceptance(text),
        "public_behavior": draft_mod.public_behavior(text) or "",
    }
    try:
        verdict = draft_mod.review_ticket(text, review_text, review_call,
                                        workflow=workflow_block)
    except Exception as exc:  # noqa: BLE001 — a broken reviewer is a refusal
        verdict = draft_mod.ReviewResult(False, (f"the reviewer could not answer: {exc}",),
                                       "unknown", "")
    if not verdict.ok:
        state.phase = PHASE_TICKET_NEEDS_REVISION
        state.model_review = {"ok": False, "problems": list(verdict.problems),
                             "public_behavior": verdict.public_behavior}
        state.stages["review"] = {"status": "FAIL",
                                 "problems": list(verdict.problems)}
        self._save(state)
        raise WorkflowError("independent review refused the ticket: "
                            + "; ".join(str(item) for item in verdict.problems[:6]))
    expected = draft_mod.public_behavior(text)
    if verdict.public_behavior not in ("required", "none"):
        state.phase = PHASE_TICKET_NEEDS_REVISION
        state.model_review = {"ok": False, "problems": (
            "the independent review did not record the public-behavior decision",)}
        self._save(state)
        raise WorkflowError("independent review did not record the public-behavior decision")
    if verdict.public_behavior != expected:
        state.phase = PHASE_TICKET_NEEDS_REVISION
        state.model_review = {"ok": False, "problems": (
            f"the review decided {verdict.public_behavior!r}, the ticket says {expected!r}",)}
        self._save(state)
        raise WorkflowError("the review's public-behavior decision disagrees with the ticket")
    if not verdict.reason:
        state.phase = PHASE_TICKET_NEEDS_REVISION
        state.model_review = {"ok": False, "problems": (
            "the independent review recorded no reason",)}
        self._save(state)
        raise WorkflowError("the independent review recorded no reason")
    state.model_review = {
        "ok": True,
        "public_behavior": verdict.public_behavior,
        "reason": verdict.reason,
        "acceptance_map": list(draft_mod.parse_acceptance(text)),
        "digest": sha256_text(text),
        "binding": _model_binding(review_call, "reviewer"),
        "reviewed_at": now_utc(),
    }
    state.stages["review"] = {"status": "PASS", "digest": state.model_review["digest"]}


def _finalize_for_approval(self: "WorkflowDriver", state: WorkflowState, text: str,
                           *, reason: str = "") -> None:
    """Move reviewed text to the approved (open) digest, or back to revision.

    A queued draft is reviewed queued, then opened and reviewed again before
    the workflow holds; only the final open bytes can be approved or committed.
    """
    problems = draft_mod._workflow_problems(
        text, round_no=state.ticket_number, tasks_dir=self.target / "epic-tasks",
        exempt_path=state.ticket_path, artifact=None, repo=self.target)
    if problems:
        return self._revision_hold(state, text, problems, reason=reason or "lint")
    if _is_queued(text):
        try:
            self._review_ticket(state, text, brief=state.brief)
        except WorkflowError as exc:
            return self._revision_hold(state, text, [str(exc)], reason="review")
        opened = _set_status(text, "open")
        open_problems = draft_mod._workflow_problems(
            opened, round_no=state.ticket_number,
            tasks_dir=self.target / "epic-tasks", exempt_path=state.ticket_path,
            artifact=None, repo=self.target)
        if open_problems:
            return self._revision_hold(state, opened, open_problems,
                                       reason="open lint")
        try:
            self._review_ticket(state, opened, brief=state.brief)
        except WorkflowError as exc:
            self._revision_hold(state, _set_status(text, "queued"), [str(exc)],
                               reason="review")
            return
        text = opened
    else:
        try:
            self._review_ticket(state, text, brief=state.brief)
        except WorkflowError as exc:
            return self._revision_hold(state, text, [str(exc)], reason="review")
    # The held bytes are exactly the bytes that will be approved and committed.
    self._write_ticket_bytes(state, text)
    state.ticket_blob_sha = _git_blob(self.target, state.ticket_path, text)
    state.ticket_sha256 = sha256_text(text)
    state.phase = PHASE_TICKET_READY
    state.stages["final_review"] = {"status": "PASS", "digest": state.ticket_sha256}
    state.stages["approval"] = {"status": "PENDING", "digest": state.ticket_sha256}
    self._save(state)
    self._print_ready(state)


def _revision_hold(self: "WorkflowDriver", state: WorkflowState, text: str,
                   problems: Iterable[str], *, reason: str) -> None:
    """Hold at `ticket_needs_revision`, keeping the queued bytes and findings."""
    problems = [str(item) for item in problems]
    state.phase = PHASE_TICKET_NEEDS_REVISION
    state.model_review = {"ok": False, "problems": problems,
                         "public_behavior": draft_mod.public_behavior(text) or "unknown"}
    state.stages["review"] = {"status": "FAIL", "reason": reason,
                             "problems": problems}
    state.ticket_sha256 = sha256_text(text)
    state.ticket_blob_sha = _git_blob(self.target, state.ticket_path, text)
    self._save(state)
    print(f"workflow {state.workflow_id}: needs revision ({reason})", file=os.sys.stderr)
    for problem in problems[:8]:
        print(f"  - {problem}", file=os.sys.stderr)
    print(f"  next: workflow resume --target {self.target} --id {state.workflow_id} "
          f"--revise ticket --reason \"...\"", file=os.sys.stderr)


def _git_blob(repo: Path, relative: str, text: str) -> Optional[str]:
    """The Git blob ID *text* would have at *relative*."""
    try:
        import hashlib
        data = text.encode("utf-8")
        header = b"blob " + str(len(data)).encode() + b"\0"
        return hashlib.sha1(header + data).hexdigest()
    except Exception:  # noqa: BLE001
        return None


def _revise_ticket(self: "WorkflowDriver", state: WorkflowState, *,
                   reason: str, allow_queued: bool = False) -> None:
    """Create a saved revision, review it, and hold or open it.

    The prior bytes and the findings are persisted before any ticket file is
    written. The new revision stays queued while under review; after it passes
    it is opened and reviewed one final time, exactly like an initial draft.
    """
    current = _read_text(self.target / (state.ticket_path or ""))
    findings = list((state.model_review or {}).get("problems") or [])
    if not findings and state.model_review and state.model_review.get("ok"):
        findings = [reason or "revision requested"]
    if not findings:
        findings = ["revision requested"]
    state.revisions.append({
        "revision": len(state.revisions) + 1,
        "path": state.ticket_path,
        "status": "queued" if _is_queued(current) else "open",
        "base_blob_sha": state.ticket_blob_sha,
        "base_sha256": sha256_text(current),
        "findings": findings,
        "reason": reason,
        "created_at": now_utc(),
    })
    state.stages["revision"] = {"status": "SAVED", "revision": len(state.revisions),
                               "findings": findings}
    self._save(state)

    llm_call, _review = self._resolve_models()
    budget = self._int("contest", "draft_map_budget", 8000)
    maps = draft_mod.maps_text(self.target / ".collect", budget)
    artifact = draft_mod.load_artifact(self.target / ".collect")
    evidence = _EvidenceShim(state.plan["evidence"]) if state.plan.get("evidence") else None
    prompt = draft_mod.build_prompt(
        state.brief, maps, round_no=state.ticket_number,
        sources=draft_mod.brief_sources(self.target, state.brief, budget),
        rules=draft_mod.repo_rules(self.target, budget),
        evidence=evidence,
        workflow_block={
            "workflow_id": state.workflow_id,
            "brief_sha256": state.brief_sha256,
            "acceptance_map": draft_mod.parse_acceptance(current),
            "public_behavior": draft_mod.public_behavior(current) or "",
        })
    revised = draft_mod._call(llm_call, draft_mod._rework_prompt(prompt, current, findings))
    revised = draft_mod._stamp_workflow(revised, state.workflow_id, state.brief_sha256)
    revised = _set_status(revised, "queued")
    self._write_ticket_bytes(state, revised)
    problems = draft_mod._workflow_problems(
        revised, round_no=state.ticket_number, tasks_dir=self.target / "epic-tasks",
        exempt_path=state.ticket_path, artifact=artifact, repo=self.target)
    if problems:
        state.phase = PHASE_TICKET_NEEDS_REVISION
        state.model_review = {"ok": False, "problems": problems}
        state.stages["revision_review"] = {"status": "FAIL", "problems": problems}
        self._save(state)
        print(f"workflow {state.workflow_id}: revision needs revision", file=os.sys.stderr)
        for problem in problems[:8]:
            print(f"  - {problem}", file=os.sys.stderr)
        return
    try:
        self._review_ticket(state, revised, brief=state.brief)
    except WorkflowError as exc:
        state.phase = PHASE_TICKET_NEEDS_REVISION
        state.model_review = {"ok": False, "problems": [str(exc)]}
        state.stages["revision_review"] = {"status": "FAIL", "problems": [str(exc)]}
        self._save(state)
        print(f"workflow {state.workflow_id}: revision review failed", file=os.sys.stderr)
        return
    opened = _set_status(revised, "open")
    open_problems = draft_mod._workflow_problems(
        opened, round_no=state.ticket_number, tasks_dir=self.target / "epic-tasks",
        exempt_path=state.ticket_path, artifact=artifact, repo=self.target)
    if open_problems:
        revised = _set_status(revised, "queued")
        self._write_ticket_bytes(state, revised)
        state.phase = PHASE_TICKET_NEEDS_REVISION
        state.model_review = {"ok": False, "problems": open_problems}
        state.stages["revision_review"] = {"status": "FAIL", "problems": open_problems}
        self._save(state)
        return
    try:
        self._review_ticket(state, opened, brief=state.brief)
    except WorkflowError as exc:
        revised = _set_status(revised, "queued")
        self._write_ticket_bytes(state, revised)
        state.phase = PHASE_TICKET_NEEDS_REVISION
        state.model_review = {"ok": False, "problems": [str(exc)]}
        state.stages["revision_review"] = {"status": "FAIL", "problems": [str(exc)]}
        self._save(state)
        return
    self._write_ticket_bytes(state, opened)
    state.ticket_blob_sha = _git_blob(self.target, state.ticket_path, opened)
    state.ticket_sha256 = sha256_text(opened)
    state.phase = PHASE_TICKET_READY
    state.stages["final_review"] = {"status": "PASS", "digest": state.ticket_sha256}
    state.stages["approval"] = {"status": "PENDING", "digest": state.ticket_sha256}
    self._save(state)
    self._print_ready(state)


def _write_ticket_bytes(self: "WorkflowDriver", state: WorkflowState, text: str) -> None:
    """Write the ticket bytes atomically, without touching Git."""
    path = self.target / (state.ticket_path or "")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


# ── publication and dispatch ───────────────────────────────────────────────


def _git(self: "WorkflowDriver", *args: str, timeout: int = 120) -> tuple:
    """`git -C target args` as (returncode, stdout, stderr); never raises."""
    try:
        proc = subprocess.run(["git", "-C", str(self.target), *args],
                             capture_output=True, text=True, errors="replace",
                             timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _tracked_dirty(self: "WorkflowDriver", exclude: Iterable[str]) -> list:
    """Tracked paths with local changes, minus *exclude* and contest-out."""
    code, out, _err = self._git("status", "--porcelain", "--untracked-files=no")
    if code != 0:
        raise WorkflowError(f"{self.target} cannot be read with git status")
    excluded = set(exclude)
    dirty = []
    for line in out.splitlines():
        if not line.strip():
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ")[-1].strip()
        if path in excluded or path == "contest-out" or path.startswith("contest-out/"):
            continue
        dirty.append(path)
    return dirty


def _publish_ticket(self: "WorkflowDriver", state: WorkflowState, text: str,
                   message: str) -> tuple[str, str]:
    """Commit the exact approved bytes on contest-legs and return (sha, blob).

    Only the journaled ticket (and helper scripts that are genuinely missing)
    may be committed. An unrelated tracked edit, a diverged contest-legs or a
    missing base refuses before any write. An identical approved commit is
    reused rather than recreated.
    """
    rel = state.ticket_path or ""
    dirty = _tracked_dirty(self, {rel})
    if dirty:
        raise WorkflowError(
            "refusing to publish with unrelated tracked edits: " + ", ".join(dirty[:8]))
    helpers = [name for name in draft_mod.CONTEST_SCRIPTS
               if not (self.target / name).is_file()]
    allowed = {rel, *helpers}

    code, tip, _err = self._git("rev-parse", "--verify", "refs/heads/contest-legs")
    branch_exists = code == 0
    base = state.original_head
    if branch_exists:
        code, _out, err = self._git("merge-base", "--is-ancestor", base, "contest-legs")
        if code != 0:
            raise WorkflowError(
                f"contest-legs has diverged from {base}; refusing to publish. "
                f"git says: {err.strip()}")
    else:
        code, _out, err = self._git("checkout", "-b", "contest-legs", base)
        if code != 0:
            raise WorkflowError(f"cannot create contest-legs at {base}: {err.strip()}")
        branch_exists = True
        code, tip, _err = self._git("rev-parse", "HEAD")
        tip = tip.strip()

    # Reuse an identical approved commit when the branch tip already carries it.
    code, head, _err = self._git("rev-parse", "HEAD")
    head = head.strip()
    current_blob = self._git("rev-parse", f"HEAD:{rel}")[1].strip() if code == 0 else ""
    target_blob = _git_blob(self.target, rel, text)
    if branch_exists and head == tip.strip() and current_blob == target_blob:
        state.ticket_commit_sha = head
        state.ticket_blob_sha = current_blob
        state.ticket_sha256 = sha256_text(text)
        state.stages["publication"] = {"status": "REUSED", "commit": head,
                                      "blob": current_blob}
        self._save(state)
        return head, current_blob

    code, _out, err = self._git("checkout", "-q", "contest-legs")
    if code != 0:
        raise WorkflowError(f"cannot check out contest-legs: {err.strip()}")
    self._write_ticket_bytes(state, text)
    paths = [rel]
    copied = []
    source_dir = Path(draft_mod.RUNNER_SCRIPTS_DIR)
    for name in helpers:
        source = source_dir / Path(name).name
        if not source.is_file():
            raise WorkflowError(f"{source} is missing — {name} cannot be copied in")
        self.target.joinpath(name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, self.target / name)
        paths.append(name)
        copied.append(name)
    code, _out, err = self._git("add", "--", *paths)
    if code != 0:
        raise WorkflowError(f"cannot stage {', '.join(paths)}: {err.strip()}")
    code, _out, err = self._git("commit", "-q", "-m", message, "--", *paths)
    if code != 0:
        raise WorkflowError(f"cannot commit {', '.join(paths)}: {err.strip()}")
    code, new_tip, _err = self._git("rev-parse", "HEAD")
    new_tip = new_tip.strip()
    blob = self._git("rev-parse", f"HEAD:{rel}")[1].strip()
    state.ticket_commit_sha = new_tip
    state.ticket_blob_sha = blob
    state.ticket_sha256 = sha256_text(text)
    state.stages["publication"] = {"status": "COMMITTED", "commit": new_tip,
                                  "blob": blob, "paths": paths}
    self._save(state)
    return new_tip, blob


def _round_state(out_dir: Path | str) -> Optional[Any]:
    """The round's saved RoundState, or None when absent/malformed."""
    from tools.contest.runner import RoundState
    path = Path(out_dir) / "state.json"
    try:
        return RoundState.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _round_terminal(state: Any) -> bool:
    """Whether every entrant is terminal (READY counts as finished)."""
    from tools.contest.runner import AgentState
    if state is None or not state.agents:
        return False
    terminal = {agent.value for agent in (
        AgentState.READY, AgentState.GAVE_UP, AgentState.STALLED,
        AgentState.ERROR, AgentState.DEAD)}
    return all(getattr(agent.state, "value", agent.state) in terminal
               for agent in state.agents)


def _run_argv(self: "WorkflowDriver", state: WorkflowState, *, resume: bool) -> list:
    """The production `run` arguments: explicit target, roster, ticket, base, out, legs."""
    contest = state.contest or {}
    number = state.ticket_number
    out = Path(contest.get("output") or (self.target / OUT_DIRNAME / str(number)))
    argv = [
        "run",
        "--ticket", str(number),
        "--target", str(self.target),
        "--base", str(contest.get("base_sha") or state.ticket_commit_sha or ""),
        "--out", str(out),
        "--legs", "1",
    ]
    if self.roster:
        argv += ["--roster", self.roster]
    elif (self.host_root / "contest.ini").is_file():
        argv += ["--roster", str(self.host_root / "contest.ini")]
    if resume:
        argv.append("--resume")
    return argv


def _invoke_runner(self: "WorkflowDriver", argv: list[str]) -> int:
    """Call the injected contest runner, or production `cmd_run` from the host."""
    from tools.contest import cli
    if self.contest_runner is None:
        namespace = cli._parser().parse_args(argv)
        namespace.cmd = "run"
        namespace.func = None
        namespace._draft_profile_sha256 = None
        previous = os.getcwd()
        # The host checkout owns agents.ini and the executor config.
        try:
            os.chdir(self.host_root)
            return cli.cmd_run(namespace)
        finally:
            os.chdir(previous)
    fn = self.contest_runner
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    accepts_kwargs = any(p.kind is p.VAR_KEYWORD for p in params.values())
    names = set(params)
    positional = [p for p in params.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    if (len(positional) == 2 and names & {"target", "repo", "repo_path"}
            and names & {"argv", "args"}):
        try:
            return int(fn(self.target, argv) or 0)
        except TypeError:
            pass
    positional = [p for p in params.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    try:
        if accepts_kwargs:
            return int(fn(argv=argv, args=None) or 0)
        if "argv" in names:
            if "args" in names:
                return int(fn(argv=argv, args=None) or 0)
            if len(positional) == 1:
                return int(fn(argv=argv) or 0)
            return int(fn(argv) or 0)
        if "args" in names:
            return int(fn(argv) or 0)
        if len(positional) == 1:
            return int(fn(argv) or 0)
        if len(positional) == 2:
            return int(fn(argv, None) or 0)
        return int(fn(argv) or 0)
    except TypeError:
        # A runner that takes only the parsed arguments object.
        namespace = cli._parser().parse_args(argv)
        namespace.cmd = "run"
        namespace.func = None
        return int(fn(namespace) or 0)


def _recheck_plan(self: "WorkflowDriver", state: WorkflowState) -> None:
    """Re-prepare the imported plan task and compare its evidence digest.

    A plan that moved, lost its evidence or became ineligible invalidates the
    ticket review and holds at `ticket_needs_revision`; nothing is published.
    """
    plan = state.plan or {}
    plan_path = plan.get("plan_path")
    task_id = plan.get("task_id")
    expected = plan.get("evidence_sha256")
    if not plan_path or not task_id or not expected:
        return
    config_path = (self.auto_config_path or self.config_path
                   or str(self.host_root / "agents.ini"))
    import configparser
    parser = configparser.ConfigParser()
    try:
        if Path(config_path).is_file():
            parser.read(config_path, encoding="utf-8")
        else:
            parser.read_string("")
        from tools.contest import plan_input
        result = plan_input.prepare_plan_task(
            self.target, plan.get("source_sha") or state.original_head,
            Path(plan_path), task_id, parser, config_path=config_path)
    except Exception as exc:  # noqa: BLE001 — a broken recheck holds, never publishes
        state.phase = PHASE_TICKET_NEEDS_REVISION
        state.model_review = {"ok": False, "problems": [
            f"the plan evidence could not be rechecked: {exc}"]}
        self._save(state)
        raise WorkflowError(f"plan evidence recheck failed: {exc}")
    if not result.ok or result.evidence is None:
        reason = result.refusal.reason if result.refusal is not None else "not verified"
        state.phase = PHASE_TICKET_NEEDS_REVISION
        state.model_review = {"ok": False, "problems": [
            f"the plan task is no longer verified: {reason}"]}
        self._save(state)
        raise WorkflowError(f"plan evidence drifted; revise the ticket: {reason}")
    digest = sha256_text(json.dumps(_jsonable(result.evidence), sort_keys=True))
    if digest != expected:
        state.phase = PHASE_TICKET_NEEDS_REVISION
        state.model_review = {"ok": False, "problems": [
            "the plan evidence changed since the ticket was drafted"]}
        state.stages["plan_recheck"] = {"status": "FAIL", "expected": expected,
                                       "actual": digest}
        self._save(state)
        raise WorkflowError("plan evidence drifted; revise the ticket")
    state.stages["plan_recheck"] = {"status": "PASS", "digest": digest}
    self._save(state)


def _verify_dispatch_ticket(self: "WorkflowDriver", state: WorkflowState) -> None:
    """The pinned base carries exactly this ticket path and blob.

    Refuses before any runner invocation when the path/blob moved, when a
    foreign file shares the number, or when the commit is not an ancestor of
    the base. This is the integer-to-path/blob pin the run needs.
    """
    base = state.ticket_commit_sha or (state.contest or {}).get("base_sha") or ""
    rel = state.ticket_path or ""
    if not base or not rel:
        raise WorkflowError("cannot verify the dispatch ticket: no base or path")
    # Recheck the target profile at the pinned base: a drifted profile refuses
    # before any model call or dispatch instead of silently rerunning.
    try:
        current_profile = _profile_for(self, self.target, base)
    except WorkflowError as exc:
        raise WorkflowError(f"target profile drifted at {base}: {exc}") from exc
    recorded_profile = state.target_profile or {}
    if (current_profile.sha256 != recorded_profile.get("sha256")
            or current_profile.mode != recorded_profile.get("mode")):
        raise WorkflowError(
            f"target profile drifted since the workflow started "
            f"({recorded_profile.get('mode')}/{str(recorded_profile.get('sha256'))[:12]} "
            f"!= {current_profile.mode}/{current_profile.sha256[:12]}); "
            "refusing before dispatch")
    blob = git_out(self.target, "rev-parse", f"{base}:{rel}")
    if blob is None:
        raise WorkflowError(f"the pinned base {base} does not contain {rel}")
    if state.ticket_blob_sha and blob != state.ticket_blob_sha:
        raise WorkflowError(
            f"the pinned base blob for {rel} is {blob}, not the approved "
            f"{state.ticket_blob_sha}; refusing before dispatch")
    number = state.ticket_number
    if number is not None:
        listed = git_out(self.target, "ls-tree", "-r", "--name-only", base, "--", "epic-tasks") or ""
        matches = [line for line in listed.splitlines()
                   if (match := _TICKET_NAME_RE.match(Path(line).name))
                   and int(match.group(1)) == int(number)]
        if len(matches) != 1 or Path(matches[0]).as_posix() != rel:
            raise WorkflowError(
                f"the pinned base has {len(matches)} ticket files for number "
                f"{number}, expected exactly {rel}; refusing before dispatch")


def _dispatch(self: "WorkflowDriver", state: WorkflowState, *, resume: bool = False) -> int:
    """Run or resume the contest for this workflow, then advance the phase."""
    if not state.ticket_commit_sha:
        raise WorkflowError("cannot dispatch without a committed ticket")
    contest = dict(state.contest or {})
    contest.setdefault("base_sha", state.ticket_commit_sha)
    contest.setdefault("profile_sha256", (state.target_profile or {}).get("sha256"))
    contest.setdefault("output", str(self.target / OUT_DIRNAME / str(state.ticket_number)))
    state.contest = contest
    out = Path(contest["output"])
    existing = _round_state(out)
    if existing is not None and _round_terminal(existing):
        state.phase = PHASE_HARVESTING
        self._save(state)
        return EXIT_OK
    self._verify_dispatch_ticket(state)
    argv = self._run_argv(state, resume=resume and existing is not None)
    state.stages["dispatch"] = {"status": "INTENT", "argv": argv,
                               "at": now_utc()}
    self._save(state)
    code = self._invoke_runner(argv)
    round_state = _round_state(out)
    if code == 0 or (code == EXIT_NO_READY and round_state is not None):
        if round_state is not None and _round_terminal(round_state):
            state.contest = dict(contest, round=state.ticket_number,
                                 base_sha=state.ticket_commit_sha, output=str(out),
                                 terminal=True, exit_code=code)
            state.phase = PHASE_HARVESTING
            self._save(state)
            return EXIT_OK
        state.contest = dict(contest, round=state.ticket_number,
                             base_sha=state.ticket_commit_sha, output=str(out),
                             terminal=False, exit_code=code)
        state.phase = PHASE_RUNNING
        self._save(state)
        return EXIT_OK
    state.contest = dict(contest, round=state.ticket_number,
                         base_sha=state.ticket_commit_sha, output=str(out),
                         terminal=False, exit_code=code, error="contest runner failed")
    state.phase = PHASE_FAILED
    self._save(state)
    print(f"workflow {state.workflow_id}: contest runner exited {code}", file=os.sys.stderr)
    return EXIT_FAILED


def _resume_round_if_needed(self: "WorkflowDriver", state: WorkflowState) -> int:
    """Resume a nonterminal saved round with `--resume`; terminal rounds are reused."""
    out = Path((state.contest or {}).get("output")
               or self.target / OUT_DIRNAME / str(state.ticket_number))
    round_state = _round_state(out)
    if round_state is None:
        return EXIT_OK
    if _round_terminal(round_state):
        state.phase = PHASE_HARVESTING
        self._save(state)
        return EXIT_OK
    return self._dispatch(state, resume=True)


def _after_dispatch(self: "WorkflowDriver", state: WorkflowState) -> int:
    """Move a dispatched/terminal round to the report when the contest is done.

    A public-behavior `none` exemption skips pack approval and execution and is
    persisted as such. When an observer runner is injected it runs with the
    workflow's exact inputs and pins its redacted status/pack digest; otherwise
    an enabled observer is recorded NOT RUN rather than assumed PASS.
    """
    if state.phase in (PHASE_RUNNING, PHASE_HARVESTING, PHASE_OBSERVING,
                      PHASE_REVIEWING_RESULTS, PHASE_MECHANICAL):
        out = Path((state.contest or {}).get("output")
                   or self.target / OUT_DIRNAME / str(state.ticket_number))
        round_state = _round_state(out)
        if round_state is not None and _round_terminal(round_state):
            behavior = (state.model_review or {}).get("public_behavior")
            if behavior == "none" and not state.observer:
                state.observer = {"status": "SKIPPED",
                                  "reason": "public behavior none; no pack "
                                            "approval or execution",
                                  "at": now_utc()}
                self._save(state)
            elif not state.observer and self.observer_runner is not None:
                try:
                    result = self.observer_runner({
                        "workflow_id": state.workflow_id,
                        "target": str(self.target),
                        "out": str(out),
                        "round": round_state,
                        "acceptance_map": (state.model_review or {}).get(
                            "acceptance_map", []),
                        "public_behavior": behavior,
                        "ticket_path": state.ticket_path,
                        "base_sha": state.ticket_commit_sha,
                        "roster": self.roster,
                        "budget_sec": self.observer_budget,
                    })
                    if isinstance(result, Mapping):
                        state.observer = dict(result)
                        state.observer.setdefault("status", "COMPLETE")
                        self._save(state)
                except Exception as exc:  # noqa: BLE001 — fail-open to NOT RUN
                    state.observer = {"status": "NOT RUN",
                                      "reason": f"observer runner failed: {exc}",
                                      "at": now_utc()}
                    self._save(state)
            elif not state.observer:
                state.observer = {"status": "NOT RUN",
                                  "reason": "no observer runner was injected; "
                                            "the observer is not part of this "
                                            "driver invocation",
                                  "at": now_utc()}
                self._save(state)
            state.phase = PHASE_REVIEWING_RESULTS
            self._save(state)
            return self._mechanical(state)
        if state.phase == PHASE_RUNNING and (state.contest or {}).get("terminal"):
            state.phase = PHASE_REVIEWING_RESULTS
            self._save(state)
            return self._mechanical(state)
    return EXIT_OK


# ── mechanical report ───────────────────────────────────────────────────────


def _candidate_eligible(self: "WorkflowDriver", run: Any, base_sha: str) -> bool:
    """READY with a commit exactly one above base in its own recorded workspace."""
    from tools.contest.runner import AgentState
    if getattr(run, "state", None) is not AgentState.READY:
        return False
    commit = getattr(run, "commit", None)
    if not commit:
        return False
    workspace = getattr(run, "workspace", None)
    path = getattr(workspace, "path", None)
    if not path:
        return False
    count = git_out(path, "rev-list", "--count", f"{base_sha}..{commit}")
    if count != "1":
        return False
    return git_ok(path, "merge-base", "--is-ancestor", base_sha, commit)


def _mechanical(self: "WorkflowDriver", state: WorkflowState) -> int:
    """Build `<out>/workflow/report.json` and `REPORT.md` and mark the phase.

    Every mechanical stage is one of PASS/FAIL/NOT RUN/NOT APPLICABLE/NEEDS
    REVIEW. Nothing is PASS without evidence: absent harvest, cross or observer
    artifacts are NOT RUN, and a required check that cannot run blocks a PASS.
    The model section is explicitly NOT RUN until ticket 332 lands.
    """
    out = Path((state.contest or {}).get("output")
               or self.target / OUT_DIRNAME / str(state.ticket_number))
    round_state = _round_state(out)
    workflow_dir = out / "workflow"
    workflow_dir.mkdir(parents=True, exist_ok=True)
    base = state.ticket_commit_sha or (state.contest or {}).get("base_sha") or ""
    agents = list(getattr(round_state, "agents", None) or [])
    entrants = []
    eligible = []
    for run in agents:
        agent = getattr(run, "agent", None)
        name = getattr(agent, "name", "") if agent is not None else ""
        commit = getattr(run, "commit", None)
        is_ready = getattr(getattr(run, "state", None), "value", None) == "READY"
        ok = is_ready and bool(commit) and bool(getattr(run, "workspace", None)) \
            and self._candidate_eligible(run, base)
        entrants.append({
            "name": name, "state": getattr(getattr(run, "state", None), "value", None),
            "commit": commit, "eligible": ok,
            "workspace": str(getattr(getattr(run, "workspace", None), "path", "") or ""),
        })
        if ok:
            eligible.append(name)

    stages: dict = {}
    if round_state is None:
        stages["contest"] = {"status": "NOT RUN",
                            "reason": "no round state.json at " + str(out)}
    else:
        stages["contest"] = {"status": "PASS", "round": round_state.round_no,
                            "base_sha": round_state.base_sha,
                            "entrants": len(entrants),
                            "eligible_candidates": eligible}

    suite_cells = {}
    suite_failures = []
    for entry in entrants:
        if not entry["eligible"]:
            continue
        run = next((r for r in agents
                    if getattr(r, "commit", None) == entry["commit"]), None)
        harvest = getattr(run, "harvest", None) or {}
        verdict = harvest.get("verdict") if isinstance(harvest, dict) else None
        suite_cells[entry["name"]] = {"status": verdict or "NOT RUN",
                                     "reasons": harvest.get("reasons", [])
                                     if isinstance(harvest, dict) else []}
        if verdict != "PASS":
            suite_failures.append(entry["name"])
    if eligible and not suite_failures:
        stages["suite"] = {"status": "PASS", "cells": suite_cells}
    elif eligible and suite_failures:
        stages["suite"] = {"status": "FAIL", "cells": suite_cells,
                          "reason": "harvest failure: " + ", ".join(suite_failures)}
    else:
        stages["suite"] = {"status": "NOT RUN",
                          "reason": "no eligible candidates with a verified commit"}

    cross_path = out / "cross.json"
    cross = None
    if cross_path.is_file():
        try:
            cross = json.loads(cross_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cross = None
    if cross is None:
        stages["cross"] = {"status": "NOT RUN",
                          "reason": "no published cross.json under " + str(out)}
    else:
        cells = cross.get("cells") if isinstance(cross, dict) else None
        if not isinstance(cells, dict) or not cells:
            stages["cross"] = {"status": "NOT RUN", "reason": "cross.json has no cells"}
        else:
            ranks = {"PASS": 0, "NEEDS REVIEW": 1, "NOT RUN": 2, "FAIL": 3}
            verdict = "PASS"
            reasons = []
            for name, cell in cells.items():
                if not isinstance(cell, dict):
                    continue
                cell_status = str(cell.get("status") or cell.get("verdict") or "").upper()
                if cell_status == "FAIL":
                    verdict = "FAIL"
                    reasons.append(f"{name}: FAIL")
                elif cell_status == "NOT RUN":
                    if ranks[verdict] <= ranks["NOT RUN"]:
                        verdict = "NOT RUN"
                    reasons.append(f"{name}: NOT RUN")
                elif cell_status == "NEEDS REVIEW":
                    if verdict == "PASS":
                        verdict = "NEEDS REVIEW"
                    reasons.append(f"{name}: NEEDS REVIEW")
            stages["cross"] = {"status": verdict, "cells": cells,
                              "reasons": reasons or None}

    blackbox = None
    observer_state = out / "workflow" / "observer" / "state.json"
    if observer_state.is_file():
        try:
            data = json.loads(observer_state.read_text(encoding="utf-8"))
            blackbox = data.get("blackbox_status") or data.get("stage")
        except (OSError, ValueError):
            blackbox = None
    stages["blackbox"] = ({"status": str(blackbox).upper(), "reason": None}
                         if blackbox else
                         {"status": "NOT RUN",
                          "reason": "the observer published no verdict for the base/candidates"})

    stages["model_review"] = {"status": "NOT RUN",
                             "reason": "ticket 332 not installed"}

    order = {"FAIL": 0, "NOT RUN": 1, "NEEDS REVIEW": 2, "PASS": 3}
    overall = "PASS"
    for stage in ("suite", "cross", "blackbox"):
        status = str(stages.get(stage, {}).get("status", "NOT RUN")).upper()
        if order.get(status, 1) < order.get(overall, 3):
            overall = status
    stages["overall"] = {"status": overall,
                        "reason": None if overall == "PASS" else
                        "at least one required mechanical stage is not PASS"}

    report = {
        "version": 1,
        "workflow_id": state.workflow_id,
        "target": state.target,
        "base_sha": base,
        "ticket_number": state.ticket_number,
        "ticket_path": state.ticket_path,
        "ticket_commit_sha": state.ticket_commit_sha,
        "ticket_sha256": state.ticket_sha256,
        "phase": PHASE_COMPLETE,
        "entrants": entrants,
        "eligible_candidates": eligible,
        "stages": stages,
        "created_at": now_utc(),
    }
    _atomic_write_json(workflow_dir / "report.json", report)

    def cell(name: str) -> str:
        stage = stages.get(name) or {}
        status = str(stage.get("status", "NOT RUN")).upper()
        reason = stage.get("reason")
        return f"{status}" + (f" — {reason}" if reason else "")

    lines = [
        f"# Workflow report — {state.workflow_id}",
        "",
        f"- target: `{state.target}`",
        f"- base: `{base}`",
        f"- ticket: `{state.ticket_path}` ({state.ticket_number})",
        f"- ticket commit: `{state.ticket_commit_sha or '—'}`",
        f"- ticket SHA-256: `{state.ticket_sha256 or '—'}`",
        f"- phase: `{PHASE_COMPLETE}`",
        "",
        "## Entrants",
        "",
        "| entrant | state | commit | eligible |",
        "| --- | --- | --- | --- |",
    ]
    for entry in entrants:
        lines.append(f"| {entry['name']} | {entry['state']} | "
                     f"`{entry['commit'] or '—'}` | "
                     f"{'yes' if entry['eligible'] else 'no'} |")
    lines += [
        "",
        "## Mechanical stages",
        "",
        f"- contest: {cell('contest')}",
        f"- suite: {cell('suite')}",
        f"- cross: {cell('cross')}",
        f"- blackbox: {cell('blackbox')}",
        f"- model_review: NOT RUN (ticket 332 not installed)",
        f"- overall: {cell('overall')}",
        "",
        "## Next human action",
        "",
        ("All required mechanical checks passed; no further human action is "
         "recorded by this report." if overall == "PASS" else
         "Resolve the stage failures/reasons above; this report never claims PASS "
         "for a missing or failed required check."),
        "",
        "## Commands",
        "",
        f"- export: `python3 scripts/judge_epic_round.py --round {state.ticket_number} "
        f"--target {state.target} --out {out}`",
        f"- judge: `python3 scripts/judge_epic_round.py --round {state.ticket_number} "
        f"--target {state.target}`",
        "",
    ]
    (workflow_dir / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")
    state.phase = PHASE_COMPLETE
    state.stages["report"] = {"status": "PASS", "path": str(workflow_dir / "report.json"),
                             "digest": sha256_file(workflow_dir / "report.json")}
    self._save(state)
    print(f"workflow {state.workflow_id}: mechanical report written to "
          f"{workflow_dir / 'REPORT.md'} (overall {overall})")
    return EXIT_OK


# ── status and resume ───────────────────────────────────────────────────────


def cmd_workflow_status(self: "WorkflowDriver", workflow_id: Optional[str] = None,
                        *, json: bool = False) -> int:
    """Read-only status: print the workflow and never write it."""
    import json as json_module

    workflow_id = workflow_id or self.workflow_id_override
    if not workflow_id:
        print("status: an --id is required", file=os.sys.stderr)
        return EXIT_FAILED
    try:
        state = load_workflow(self.target, workflow_id)
    except WorkflowError as exc:
        print(f"status: {exc}", file=os.sys.stderr)
        return EXIT_FAILED
    if state is None:
        print(f"status: no workflow {workflow_id!r} under "
              f"{state_path(self.target, workflow_id)}", file=os.sys.stderr)
        return EXIT_FAILED
    if json:
        print(json_module.dumps(state.to_dict(), indent=2, sort_keys=True))
        return EXIT_OK
    self._print_state(state)
    if state.phase in (PHASE_TICKET_READY, PHASE_TICKET_NEEDS_REVISION,
                      PHASE_PACK_READY, PHASE_RUNNING, PHASE_HARVESTING,
                      PHASE_OBSERVING, PHASE_REVIEWING_RESULTS, PHASE_MECHANICAL,
                      PHASE_TARGET_SETUP):
        print(f"  next: workflow resume --target {self.target} --id {workflow_id}")
    return EXIT_OK


def _verify_binding(self: "WorkflowDriver", state: WorkflowState) -> Optional[str]:
    """Return a stale-binding reason when the roster/model changed since review."""
    binding = (state.model_review or {}).get("binding") or {}
    if not binding:
        return None
    _llm, review_call = self._resolve_models()
    current = _model_binding(review_call, "reviewer")
    if current.get("digest") and binding.get("digest") \
            and current["digest"] != binding["digest"]:
        return "the review model changed since the ticket was reviewed"
    roster = self.roster or str(self.host_root / "contest.ini")
    try:
        recorded = (state.extra or {}).get("roster_sha256")
        if recorded and sha256_file(roster) != recorded:
            return "the host roster changed since the review"
    except OSError:
        pass
    return None


def _approve_ticket(self: "WorkflowDriver", state: WorkflowState, digest: str,
                    actor: Optional[str]) -> int:
    """Approve the displayed ticket digest, commit it and dispatch once."""
    if not actor:
        print("approve-ticket: --actor is required for an auditable approval",
              file=os.sys.stderr)
        return EXIT_FAILED
    if not digest or not _SHA256_RE.match(digest):
        print("approve-ticket: --approve-ticket must be a SHA-256 digest",
              file=os.sys.stderr)
        return EXIT_FAILED
    path = self.target / (state.ticket_path or "")
    current = _read_text(path)
    current_digest = sha256_text(current)
    if current_digest != digest or digest != state.ticket_sha256:
        print(f"approve-ticket: stale approval — the displayed digest is "
              f"{state.ticket_sha256}, the ticket on disk is {current_digest}; "
              "refusing before any write", file=os.sys.stderr)
        return EXIT_FAILED
    if not (state.model_review or {}).get("ok"):
        print("approve-ticket: the ticket has no passing independent review; "
              "refusing", file=os.sys.stderr)
        return EXIT_FAILED
    stale = self._verify_binding(state)
    if stale:
        print(f"approve-ticket: stale approval — {stale}; revise and re-review",
              file=os.sys.stderr)
        return EXIT_FAILED
    if state.plan.get("task_id"):
        self._recheck_plan(state)
    try:
        commit, blob = _publish_ticket(self, state, current,
                                      f"workflow: approve ticket {state.workflow_id}")
    except WorkflowError as exc:
        print(f"approve-ticket: {exc}", file=os.sys.stderr)
        return EXIT_FAILED
    state.user_review = {
        "actor": actor,
        "digest": digest,
        "blob": blob,
        "commit": commit,
        "at": now_utc(),
    }
    state.approval_hashes["ticket"] = digest
    state.contest = dict(state.contest or {},
                        base_sha=commit,
                        output=str(self.target / OUT_DIRNAME / str(state.ticket_number)))
    state.phase = PHASE_TICKET_COMMITTED
    state.stages["approval"] = {"status": "APPROVED", "digest": digest,
                               "commit": commit, "actor": actor}
    self._save(state)
    print(f"workflow {state.workflow_id}: approved and committed {commit}")
    code = self._dispatch(state)
    if code != EXIT_OK:
        return code
    return self._after_dispatch(state)


def _approve_pack(self: "WorkflowDriver", state: WorkflowState, digest: str,
                 actor: Optional[str]) -> int:
    """Record a digest-bound pack approval and advance when the observer is done."""
    if not actor:
        print("approve-pack: --actor is required for an auditable approval",
              file=os.sys.stderr)
        return EXIT_FAILED
    if not digest or not _SHA256_RE.match(digest):
        print("approve-pack: --approve-pack must be a SHA-256 digest",
              file=os.sys.stderr)
        return EXIT_FAILED
    expected = (state.observer or {}).get("pack_digest") or state.approved_pack
    if expected and digest != expected:
        print(f"approve-pack: stale approval — the displayed pack digest is "
              f"{expected}, refusing before any write", file=os.sys.stderr)
        return EXIT_FAILED
    observer_dir = self.observer_dir or (workflow_dir(self.target, state.workflow_id) / "observer")
    try:
        from tools.contest import blackbox_observer as bo
        obs_state = bo._read_state(observer_dir)
    except Exception:  # noqa: BLE001 — no observer state is not fatal here
        obs_state = None
    if obs_state is not None and obs_state.stage == bo.STAGE_AWAITING_APPROVAL:
        class _Args:
            pass
        args = _Args()
        args.observer_dir = str(observer_dir)
        args.digest = digest
        args.all = False
        args.pack_id = None
        args.round = None
        args.roster = self.roster or None
        args.approver = actor
        args.entrants = None
        args.json = False
        try:
            from tools.contest.cli import _contest_main
            code = _contest_main(["observer", "approve", "--observer-dir", str(observer_dir),
                                 "--digest", digest, "--approver", actor]
                                + (["--roster", self.roster] if self.roster else []))
            if code != 0:
                print("approve-pack: the observer refused the approval",
                      file=os.sys.stderr)
                return EXIT_FAILED
        except SystemExit:
            pass
        except Exception as exc:  # noqa: BLE001 — fail-open to a named refusal
            print(f"approve-pack: could not reach the observer: {exc}",
                  file=os.sys.stderr)
            return EXIT_FAILED
    state.approved_pack = digest
    state.approval_hashes["pack"] = digest
    state.approval_hashes["pack_actor"] = actor
    state.approval_hashes["pack_at"] = now_utc()
    state.stages["pack_approval"] = {"status": "APPROVED", "digest": digest,
                                    "actor": actor}
    if state.phase == PHASE_PACK_READY:
        if (state.contest or {}).get("round") is None:
            state.phase = PHASE_TICKET_COMMITTED
            self._save(state)
            return self._dispatch(state)
        state.phase = PHASE_REVIEWING_RESULTS
        self._save(state)
        return self._mechanical(state)
    self._save(state)
    return EXIT_OK


def _disposition(self: "WorkflowDriver", state: WorkflowState, lead_id: str,
                 decision: str, digest: str, actor: Optional[str],
                 reason: Optional[str]) -> int:
    """Record a cross-lead disposition; only a digest-bound human can move it."""
    if not actor:
        print("disposition: --actor is required", file=os.sys.stderr)
        return EXIT_FAILED
    if not digest:
        print("disposition: --digest DIGEST is required in addition to the lead id",
              file=os.sys.stderr)
        return EXIT_FAILED
    if decision not in ("accept", "confirm"):
        print("disposition: --disposition must be accept or confirm", file=os.sys.stderr)
        return EXIT_FAILED
    expected = (state.extra or {}).get("lead_digest", {}).get(lead_id)
    if expected and digest != expected:
        print(f"disposition: stale digest for {lead_id}; refusing before any write",
              file=os.sys.stderr)
        return EXIT_FAILED
    state.approval_hashes[f"lead:{lead_id}"] = digest
    state.approval_hashes[f"lead:{lead_id}:actor"] = actor
    state.approval_hashes[f"lead:{lead_id}:decision"] = decision
    state.approval_hashes[f"lead:{lead_id}:reason"] = reason or ""
    state.approval_hashes[f"lead:{lead_id}:at"] = now_utc()
    state.stages.setdefault("dispositions", {})[lead_id] = {
        "decision": decision, "digest": digest, "actor": actor,
        "reason": reason or "", "at": now_utc(),
    }
    self._save(state)
    print(f"workflow {state.workflow_id}: lead {lead_id} {decision} ({digest}) by {actor}")
    return EXIT_OK


def cmd_workflow_resume(self: "WorkflowDriver", workflow_id: Optional[str] = None, *,
                       approve_ticket: Optional[str] = None,
                       approve_pack: Optional[str] = None,
                       revise: Optional[str] = None,
                       disposition: Optional[str] = None,
                       digest: Optional[str] = None,
                       actor: Optional[str] = None,
                       reason: Optional[str] = None,
                       decision: Optional[str] = None,
                       json: bool = False) -> int:
    """Apply one action, or stop at the hold when no action was given."""
    workflow_id = workflow_id or self.workflow_id_override
    if not workflow_id:
        print("resume: an --id is required", file=os.sys.stderr)
        return EXIT_FAILED
    actions = [name for name, value in (
        ("approve-ticket", approve_ticket), ("approve-pack", approve_pack),
        ("revise", revise), ("disposition", disposition)) if value is not None]
    if len(actions) > 1:
        print("resume: accept one action per invocation", file=os.sys.stderr)
        return EXIT_FAILED
    try:
        state = load_workflow(self.target, workflow_id)
    except WorkflowError as exc:
        print(f"resume: {exc}", file=os.sys.stderr)
        return EXIT_FAILED
    if state is None:
        print(f"resume: no workflow {workflow_id!r} under "
              f"{state_path(self.target, workflow_id)}", file=os.sys.stderr)
        return EXIT_FAILED
    if state.phase in (PHASE_COMPLETE, PHASE_FAILED, PHASE_ABORTED):
        if actions:
            print(f"resume: {state.phase} is terminal; refusing {actions[0]} "
                  "before any write", file=os.sys.stderr)
            return EXIT_FAILED
        print(f"workflow {workflow_id} is {state.phase}")
        return EXIT_OK

    if state.phase == PHASE_TARGET_SETUP:
        try:
            self._run_start(state)
        except WorkflowError as exc:
            print(f"resume: {exc}", file=os.sys.stderr)
            return EXIT_HOLD
        return self._hold_or_advance(state)

    if state.phase == PHASE_TICKET_READY:
        if approve_ticket is not None:
            return self._approve_ticket(state, approve_ticket, actor)
        if revise == "ticket":
            self._revise_ticket(state, reason=reason or "operator revision",
                                allow_queued=True)
            fresh = load_workflow(self.target, workflow_id)
            return (EXIT_OK if fresh is not None
                    and fresh.phase == PHASE_TICKET_READY else EXIT_HOLD)
        if disposition is not None:
            return self._disposition(state, disposition, decision or "accept",
                                    digest or "", actor, reason)
        print(f"workflow {workflow_id} is waiting for ticket approval; "
              f"displayed digest {state.ticket_sha256}", file=os.sys.stderr)
        return EXIT_HOLD

    if state.phase == PHASE_TICKET_NEEDS_REVISION:
        if revise == "ticket":
            self._revise_ticket(state, reason=reason or "operator revision",
                                allow_queued=True)
            fresh = load_workflow(self.target, workflow_id)
            return (EXIT_OK if fresh is not None
                    and fresh.phase == PHASE_TICKET_READY else EXIT_HOLD)
        if approve_ticket is not None:
            print("resume: a ticket under revision cannot be approved; "
                  "refusing before any write", file=os.sys.stderr)
            return EXIT_FAILED
        print(f"workflow {workflow_id} is at ticket_needs_revision; "
              f"findings: {(state.model_review or {}).get('problems', [])[:3]}",
              file=os.sys.stderr)
        return EXIT_HOLD

    if state.phase == PHASE_PACK_READY:
        if approve_pack is not None:
            return self._approve_pack(state, approve_pack, actor)
        if revise == "pack":
            state.approved_pack = None
            state.approval_hashes.pop("pack", None)
            state.stages["pack_revision"] = {"status": "SAVED",
                                            "reason": reason or "operator revision",
                                            "at": now_utc()}
            state.revisions.append({"revision": len(state.revisions) + 1,
                                   "kind": "pack", "reason": reason or "",
                                   "created_at": now_utc()})
            state.phase = PHASE_PACK_READY
            self._save(state)
            print(f"workflow {workflow_id}: pack revision recorded; approvals invalidated")
            return EXIT_OK
        print(f"workflow {workflow_id} is waiting for pack approval; "
              f"displayed digest {(state.observer or {}).get('pack_digest') or state.approved_pack}",
              file=os.sys.stderr)
        return EXIT_HOLD

    if state.phase in (PHASE_TICKET_COMMITTED, PHASE_RUNNING, PHASE_HARVESTING,
                       PHASE_OBSERVING, PHASE_REVIEWING_RESULTS, PHASE_MECHANICAL):
        if disposition is not None:
            return self._disposition(state, disposition, decision or "accept",
                                    digest or "", actor, reason)
        if approve_pack is not None and state.phase == PHASE_RUNNING:
            return self._approve_pack(state, approve_pack, actor)
        if approve_ticket is not None:
            print("resume: the ticket is already committed; refusing a duplicate "
                  "approval before any write", file=os.sys.stderr)
            return EXIT_FAILED
        if revise == "ticket":
            print("resume: the ticket is already committed; use --revise pack "
                  "or start a new workflow", file=os.sys.stderr)
            return EXIT_FAILED
        code = self._resume_round_if_needed(state)
        if code != EXIT_OK:
            return code
        return self._after_dispatch(state)

    print(f"workflow {workflow_id} is at {state.phase}; no action applies",
          file=os.sys.stderr)
    return EXIT_HOLD


def _hold_or_advance(self: "WorkflowDriver", state: WorkflowState) -> int:
    """After a start/resume step, report the hold or move on."""
    if state.phase in (PHASE_TICKET_READY, PHASE_TICKET_NEEDS_REVISION,
                      PHASE_PACK_READY, PHASE_TARGET_SETUP, PHASE_FAILED):
        if state.phase == PHASE_TICKET_READY:
            print(f"workflow {state.workflow_id}: ticket ready; digest "
                  f"{state.ticket_sha256}", file=os.sys.stderr)
        elif state.phase == PHASE_TICKET_NEEDS_REVISION:
            print(f"workflow {state.workflow_id}: needs revision", file=os.sys.stderr)
        else:
            print(f"workflow {state.workflow_id}: {state.phase}", file=os.sys.stderr)
        return EXIT_HOLD
    if state.phase == PHASE_TICKET_COMMITTED:
        return self._dispatch(state)
    if state.phase in (PHASE_RUNNING, PHASE_HARVESTING, PHASE_REVIEWING_RESULTS,
                      PHASE_MECHANICAL):
        return self._after_dispatch(state)
    return EXIT_HOLD


# ── method binding ──────────────────────────────────────────────────────────
# The helpers above are module-level functions taking the driver explicitly;
# bind them onto the class so `self._review_ticket(...)` and the public methods
# read naturally from the CLI, the REPL and tests.
WorkflowDriver._publish_ticket = _publish_ticket
WorkflowDriver._dispatch = _dispatch
WorkflowDriver._resume_round_if_needed = _resume_round_if_needed
WorkflowDriver._after_dispatch = _after_dispatch
WorkflowDriver._mechanical = _mechanical
WorkflowDriver._review_ticket = _review_ticket
WorkflowDriver._finalize_for_approval = _finalize_for_approval
WorkflowDriver._revision_hold = _revision_hold
WorkflowDriver._revise_ticket = _revise_ticket
WorkflowDriver._write_ticket_bytes = _write_ticket_bytes
WorkflowDriver._hold_or_advance = _hold_or_advance
WorkflowDriver._verify_binding = _verify_binding
WorkflowDriver._git = _git
WorkflowDriver._tracked_dirty = _tracked_dirty
WorkflowDriver._candidate_eligible = _candidate_eligible
WorkflowDriver._run_argv = _run_argv
WorkflowDriver._invoke_runner = _invoke_runner
WorkflowDriver._verify_dispatch_ticket = _verify_dispatch_ticket
WorkflowDriver._approve_ticket = _approve_ticket
WorkflowDriver._approve_pack = _approve_pack
WorkflowDriver._disposition = _disposition
WorkflowDriver.status = cmd_workflow_status
WorkflowDriver.resume = cmd_workflow_resume


def _run_command(self: "WorkflowDriver", argv: list, *, json: bool = False) -> int:
    """Run a workflow argv (`start`/`status`/`resume`) with this driver's target.

    A convenience for tests and wrappers that already hold a driver; the CLI
    builds the driver from its own flags and calls the same methods.
    """
    if not argv:
        print("usage: workflow start|status|resume ...", file=os.sys.stderr)
        return EXIT_FAILED
    if argv[0] == "workflow":
        argv = list(argv[1:])
    if not argv:
        print("usage: workflow start|status|resume ...", file=os.sys.stderr)
        return EXIT_FAILED
    command = argv[0]
    if command == "status":
        workflow_id = None
        if "--id" in argv:
            workflow_id = argv[argv.index("--id") + 1]
        return self.status(workflow_id, json=json)
    if command == "start":
        kwargs = {}
        if "--brief" in argv:
            kwargs["brief"] = argv[argv.index("--brief") + 1]
        if "--ticket" in argv:
            kwargs["ticket"] = argv[argv.index("--ticket") + 1]
        if "--plan" in argv:
            kwargs["plan"] = argv[argv.index("--plan") + 1]
        if "--task" in argv:
            kwargs["task"] = argv[argv.index("--task") + 1]
        if "--id" in argv:
            kwargs["workflow_id"] = argv[argv.index("--id") + 1]
        try:
            state = self.start(**kwargs)
        except WorkflowError as exc:
            print(f"workflow start: {exc}", file=os.sys.stderr)
            return EXIT_FAILED
        if state.phase in (PHASE_TICKET_READY, PHASE_TICKET_NEEDS_REVISION,
                          PHASE_PACK_READY, PHASE_TARGET_SETUP, PHASE_FAILED):
            return EXIT_HOLD
        return EXIT_OK
    if command == "resume":
        kwargs = {}
        if "--id" in argv:
            kwargs["workflow_id"] = argv[argv.index("--id") + 1]
        if "--approve-ticket" in argv:
            kwargs["approve_ticket"] = argv[argv.index("--approve-ticket") + 1]
        if "--approve-pack" in argv:
            kwargs["approve_pack"] = argv[argv.index("--approve-pack") + 1]
        if "--revise" in argv:
            kwargs["revise"] = argv[argv.index("--revise") + 1]
        if "--disposition" in argv:
            kwargs["disposition"] = argv[argv.index("--disposition") + 1]
        if "--digest" in argv:
            kwargs["digest"] = argv[argv.index("--digest") + 1]
        if "--actor" in argv:
            kwargs["actor"] = argv[argv.index("--actor") + 1]
        if "--reason" in argv:
            kwargs["reason"] = argv[argv.index("--reason") + 1]
        return self.resume(json=json, **kwargs)
    print(f"unknown workflow command {command!r}", file=os.sys.stderr)
    return EXIT_FAILED


WorkflowDriver.run = _run_command


def add_workflow_command(sub) -> None:
    """Register the `workflow` subcommand group on the contest CLI parser.

    The command functions live in `tools.contest.cli` (the ticket's named
    symbols); this only builds the argument grammar, including the quoting
    examples the runbook and the REPL help show.
    """
    from tools.contest.cli import (cmd_workflow_resume, cmd_workflow_start,
                                 cmd_workflow_status)

    workflow = sub.add_parser(
        "workflow",
        help="run and resume one target workflow end to end",
        description="WORKFLOW-3: draft/review/approve/commit a ticket, dispatch "
                    "one contest leg, drive the observer and pack approval, and "
                    "write a mechanical report. State is "
                    "<target>/contest-out/workflows/<id>/workflow.json.",
    )
    commands = workflow.add_subparsers(dest="workflow_cmd", required=True)

    start = commands.add_parser(
        "start",
        help="start a workflow from a brief, a committed ticket, or a plan task",
        description="Exactly one of --brief, --ticket, or the pair --plan/--task "
                    "is required. Quotes keep paths and briefs with spaces alive: "
                "`workflow start --target '/tmp/repo with spaces' --brief 'add a --flag'`. "
                    "Missing Auto/collect data is advisory for --brief/--ticket; an "
                    "explicit --plan/--task holds before any model call when the "
                    "plan evidence is missing, incomplete or stale.",
    )
    start.add_argument("--target", default=None, metavar="REPO",
                      help="the target git repository (default: the current directory)")
    start.add_argument("--brief", default=None, metavar="TEXT",
                      help="the brief, verbatim; quote it when it contains spaces")
    start.add_argument("--ticket", default=None, metavar="PATH",
                      help="an already committed target ticket (relative to the target)")
    start.add_argument("--plan", default=None, metavar="PATH",
                      help="an Auto plan.json (requires --task)")
    start.add_argument("--task", default=None, metavar="ID",
                      help="the plan task id to import (requires --plan)")
    start.add_argument("--id", default=None, metavar="ID",
                      help="the workflow id (default: a generated timestamp id)")
    start.add_argument("--config", default=None, metavar="HOST_INI",
                      help="the host agents.ini for Auto settings (default: the "
                           "running host's agents.ini)")
    start.add_argument("--roster", default=None, metavar="PATH",
                      help="the host roster ini (default: the host's contest.ini)")
    start.add_argument("--observer-dir", default=None, metavar="DIR",
                      help="the host-side private observer directory")
    start.add_argument("--isolation-check", default=None, metavar="HOST_EXECUTABLE",
                      help="trusted host runtime isolation verifier")
    start.add_argument("--contract", default=None, metavar="FILE",
                      help="the public contract file for observer packs")
    start.set_defaults(func=cmd_workflow_start)

    status = commands.add_parser(
        "status",
        help="print a workflow's state (read-only)",
        description="Read-only: prints the workflow state and never writes it. "
                    "`--json` emits the versioned record.",
    )
    status.add_argument("--target", default=None, metavar="REPO")
    status.add_argument("--id", required=True, metavar="ID")
    status.add_argument("--json", action="store_true", help="emit the raw state JSON")
    status.set_defaults(func=cmd_workflow_status)

    resume = commands.add_parser(
        "resume",
        help="apply one action or stop at the next approval hold",
        description="One action per invocation. Plain resume stops at approval "
                    "holds. `--approve-ticket DIGEST --actor NAME` and "
                    "`--approve-pack DIGEST --actor NAME` require the displayed "
                    "SHA-256; `--revise ticket|pack --reason TEXT` records a "
                    "revision and invalidates affected approvals; "
                    "`--disposition LEAD_ID accept|confirm --digest DIGEST "
                    "--actor NAME` requires the digest. Stale actions are refused "
                    "before any write.",
    )
    resume.add_argument("--target", default=None, metavar="REPO")
    resume.add_argument("--id", required=True, metavar="ID")
    resume.add_argument("--approve-ticket", default=None, metavar="DIGEST",
                       help="SHA-256 of the exact approved ticket bytes")
    resume.add_argument("--approve-pack", default=None, metavar="DIGEST",
                       help="SHA-256 of the pack being approved")
    resume.add_argument("--revise", default=None, choices=("ticket", "pack"),
                       metavar="ticket|pack", help="start a revision")
    resume.add_argument("--disposition", default=None, nargs=2,
                       metavar=("LEAD_ID", "accept|confirm"),
                       help="a cross-lead disposition with its digest")
    resume.add_argument("--digest", default=None, metavar="DIGEST",
                       help="the digest required by an approval/disposition")
    resume.add_argument("--actor", default=None, metavar="NAME",
                       help="the approving actor (required for approvals)")
    resume.add_argument("--reason", default=None, metavar="TEXT",
                       help="the reason for a revision/disposition")
    resume.add_argument("--config", default=None, metavar="HOST_INI",
                       help="the host agents.ini (pinned values are reused on resume)")
    resume.add_argument("--roster", default=None, metavar="PATH",
                       help="the host roster (pinned values are reused on resume)")
    resume.add_argument("--observer-dir", default=None, metavar="DIR")
    resume.add_argument("--isolation-check", default=None, metavar="HOST_EXECUTABLE")
    resume.add_argument("--contract", default=None, metavar="FILE")
    resume.set_defaults(func=cmd_workflow_resume)
