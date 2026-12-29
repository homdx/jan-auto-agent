"""tools/contest/blackbox_observer.py — WORKFLOW-2A: a blinded host-side observer.

Contest harvesting can return READY while other entrants are still working, and
handing the black-box pack to a coding agent makes it gameable.  This module is
the host-side observer that starts a contract-only pack after the first READY,
freezes it behind independent review and a human approval, and then checks each
immutable READY candidate while the contest continues.

The observer is deliberately *blinded*:

- The contest log is tailed only for low-latency *wakeups*; the validated round
  ``state.json`` is the sole source of truth.  A candidate SHA or READY status is
  never derived from log text alone.
- Authoring and review receive the approved ticket bytes, the ordered Acceptance
  map, the base public contract and the pinned target profile only — never
  candidate names, code, diffs, prompts, turns, per-agent logs, test output,
  scores or outcomes.
- The bundle and approval live behind the host-side agent-tool boundary, outside
  the target, the round output and every candidate worktree.  If the configured
  runtime cannot prove candidate tools are denied access to that private bundle,
  hidden execution is refused as ``NOT RUN`` and the missing isolation is named.
- No probe runs before a matching human approval of the exact reviewed pack
  digest.  A candidate that reaches READY during authoring/review is queued and
  checked as soon as approval completes.

Everything here is fail-open at the edges the ticket names: an absent round
state, a missing observer configuration or a broken artifact degrades to a named
``NOT RUN`` / stage and never raises into a round.  The one thing that is never
silently downgraded is an unapproved probe or an isolation the runtime cannot
prove.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

# The observer imports the pack engine lazily to keep module import light and to
# avoid a cycle with the runner and the CLI.
from tools.contest import interface_check as ic
from tools.contest.roster import ContestConfig, load_roster

__all__ = [
    "STAGES", "STAGE_WAITING", "STAGE_DRAFTING", "STAGE_REVIEWING",
    "STAGE_AWAITING_APPROVAL", "STAGE_RUNNING", "STAGE_REWORKING",
    "STAGE_COMPLETE", "STAGE_NOT_RUN", "STAGE_PACK_REVIEW_REQUIRED",
    "BlackBoxObserver", "IsolationPolicy", "ObserverState", "RuntimeIsolation",
    "parse_contest_event", "rework_message", "observe_round",
    "redacted_status", "default_observer_dir", "rework_eligible",
    "add_observer_command",
]

#: The observer's durable stages, in the ticket's order.
STAGE_WAITING = "WAITING_FOR_READY"
STAGE_DRAFTING = "DRAFTING"
STAGE_REVIEWING = "REVIEWING"
STAGE_AWAITING_APPROVAL = "AWAITING_APPROVAL"
STAGE_RUNNING = "RUNNING"
STAGE_REWORKING = "REWORKING"
STAGE_COMPLETE = "COMPLETE"
STAGE_NOT_RUN = "NOT RUN"
STAGE_PACK_REVIEW_REQUIRED = "PACK REVIEW REQUIRED"

STAGES = (
    STAGE_WAITING, STAGE_DRAFTING, STAGE_REVIEWING, STAGE_AWAITING_APPROVAL,
    STAGE_RUNNING, STAGE_REWORKING, STAGE_COMPLETE, STAGE_NOT_RUN,
    STAGE_PACK_REVIEW_REQUIRED,
)

TERMINAL_STAGES = (STAGE_COMPLETE, STAGE_NOT_RUN, STAGE_PACK_REVIEW_REQUIRED)

OBSERVER_STATE_FILE = "observer.state.json"

#: Every stage a rework may move through; a rework never revisits a terminal one.
REWORK_STAGES = (STAGE_REWORKING, STAGE_RUNNING)

#: Names of the fields a human may pin in a redacted status digest.
REDACTED_KEYS = (
    "round_no", "leg", "stage", "pack_digest", "approval_digest", "base_sha",
    "profile_sha256", "acceptance_map_sha256", "ticket_blob_sha256",
    "approved_at", "isolated",
)

#: A stable idempotency namespace for the observer's own journal.
JOURNAL_NS = "blackbox-observer"

#: The observer protocol version, part of every resume key.
OBSERVER_VERSION = "blackbox-observer-1"

#: Lines the tail treats as a low-latency wakeup.  This is a *hint only*: the
#: observer re-reads state.json, so a false positive just costs one reconcile.
_EVENT_WORDS = (
    "READY", "REWORK", "GAVE_UP", "STALLED", "ERROR", "DEAD", "harvest",
    "state", "HARVESTING", "CREATED", "PROMPTED", "WAITING",
)
_EVENT_RE = re.compile(
    r"\b(" + "|".join(re.escape(word) for word in _EVENT_WORDS) + r")\b",
    re.IGNORECASE,
)


def parse_contest_event(line: str) -> Optional[dict]:
    """Classify one human-readable contest-log line as a wakeup hint.

    Returns ``{"kind": "wakeup"}`` when the line suggests a candidate may have
    changed state, else ``None``.  This is deliberately *not* trusted for a
    candidate SHA or a READY status: the observer reconciles the validated
    ``state.json`` and treats the log purely as a wakeup signal, so a truncated,
    rotated, duplicated or replayed line can never fabricate a READY candidate or
    a SHA.  The returned event carries no log text at all.
    """
    if not line or not isinstance(line, str):
        return None
    stripped = line.strip()
    if not stripped:
        return None
    if _EVENT_RE.search(stripped):
        return {"kind": "wakeup"}
    return None


def default_observer_dir(state, target) -> Path:
    """A host-side private directory outside the target and the round output.

    The default is under the user's home so it is never inside the target repo,
    a candidate worktree or the round's ``contest-out`` directory; a caller that
    needs a specific location (tests, a scratch machine) injects its own.  The
    directory name carries the round/leg identity so two revisions never share
    state.
    """
    target = Path(target)
    if state is not None:
        round_no = getattr(state, "round_no", 0)
        leg = getattr(state, "leg", None)
        label = str(round_no) if leg is None else f"{round_no}.{leg}"
        base = getattr(state, "base_sha", "")[:12] or "base"
    else:
        label, base = "unknown", "base"
    home = Path(os.environ.get("HOME") or tempfile.gettempdir())
    return home / ".kilo-contest" / "blackbox-observer" / f"{label}-{base}"


# ---------------------------------------------------------------------------
# Durable observer state
# ---------------------------------------------------------------------------

@dataclass
class ObserverState:
    """The observer's durable state, persisted atomically under a lock.

    Only secret-free pack identity, digest and approval metadata are pinned.
    Probe source, pack path, input values and detailed failure output never
    appear here: they live in the private bundle/results directory, never in
    workflow state or in a contestant-facing path.
    """

    version: str = OBSERVER_VERSION
    round_no: int = 0
    leg: Optional[int] = None
    stage: str = STAGE_WAITING
    target: str = ""
    git_common_dir: str = ""
    state_path: str = ""
    ticket_path: str = ""
    ticket_blob_sha256: str = ""
    base_sha: str = ""
    profile_sha256: str = ""
    acceptance_map_sha256: str = ""
    pack_digest: str = ""
    pack_path: str = ""
    reviewer: str = ""
    author: str = ""
    approver: str = ""
    approved_at: str = ""
    approval_digest: str = ""
    candidate: str = ""
    candidate_sha: str = ""
    acceptance_id: str = ""
    rework_summary: str = ""
    cell_input_digest: str = ""
    result_digest: str = ""
    attempts: dict = field(default_factory=dict)
    roster_digest: str = ""
    pending_model: str = ""
    rework_attempt: int = 0
    rework_budget: int = 0
    isolated: bool = False
    isolation_reason: str = ""
    reason: str = ""
    updated_at: float = 0.0

    @property
    def terminal(self) -> bool:
        return self.stage in TERMINAL_STAGES

    def to_dict(self) -> dict:
        data = {
            "version": self.version,
            "round_no": self.round_no,
            "stage": self.stage,
            "target": self.target,
            "git_common_dir": self.git_common_dir,
            "state_path": self.state_path,
            "ticket_path": self.ticket_path,
            "ticket_blob_sha256": self.ticket_blob_sha256,
            "base_sha": self.base_sha,
            "profile_sha256": self.profile_sha256,
            "acceptance_map_sha256": self.acceptance_map_sha256,
            "pack_digest": self.pack_digest,
            "pack_path": self.pack_path,
            "reviewer": self.reviewer,
            "author": self.author,
            "approver": self.approver,
            "approved_at": self.approved_at,
            "approval_digest": self.approval_digest,
            "candidate": self.candidate,
            "candidate_sha": self.candidate_sha,
            "acceptance_id": self.acceptance_id,
            "rework_summary": self.rework_summary,
            "cell_input_digest": self.cell_input_digest,
            "result_digest": self.result_digest,
            "attempts": self.attempts,
            "roster_digest": self.roster_digest,
            "pending_model": self.pending_model,
            "rework_attempt": self.rework_attempt,
            "rework_budget": self.rework_budget,
            "isolated": self.isolated,
            "isolation_reason": self.isolation_reason,
            "reason": self.reason,
            "updated_at": self.updated_at,
        }
        if self.leg is not None:
            data["leg"] = self.leg
        return data

    @classmethod
    def from_dict(cls, data: Mapping) -> "ObserverState":
        if not isinstance(data, Mapping):
            raise ValueError("observer state must be a mapping")
        known = {key: data.get(key) for key in (
            "version", "round_no", "leg", "stage", "target", "git_common_dir",
            "state_path", "ticket_path", "ticket_blob_sha256", "base_sha",
            "profile_sha256", "acceptance_map_sha256", "pack_digest", "pack_path",
            "reviewer", "author", "approver", "approved_at", "approval_digest",
            "candidate", "candidate_sha", "acceptance_id", "rework_summary",
            "cell_input_digest", "result_digest", "rework_attempt", "rework_budget",
            "isolated", "isolation_reason", "reason", "updated_at",
        )}
        if known["stage"] not in STAGES or known["version"] != OBSERVER_VERSION:
            raise ValueError("unrecognized observer state")
        known["attempts"] = dict(data.get("attempts", {}))
        known["roster_digest"] = data.get("roster_digest", "")
        known["pending_model"] = data.get("pending_model", "")
        known["round_no"] = int(known.get("round_no") or 0)
        leg = known.get("leg")
        known["leg"] = int(leg) if leg not in (None, "") else None
        known["rework_attempt"] = int(known.get("rework_attempt") or 0)
        known["rework_budget"] = int(known.get("rework_budget") or 0)
        known["updated_at"] = float(known.get("updated_at") or 0.0)
        known["isolated"] = bool(known.get("isolated"))
        return cls(**known)

    def pin(self, *, target=None, git_common_dir=None, state_path=None,
            ticket_path=None, ticket_blob_sha256=None, base_sha=None,
            profile_sha256=None, acceptance_map_sha256=None, round_no=None,
            leg=None, **kwargs):
        """Pin the immutable round identity once; a changed pin refuses reuse."""
        for name, value in (
            ("target", target), ("git_common_dir", git_common_dir),
            ("state_path", state_path), ("ticket_path", ticket_path),
            ("ticket_blob_sha256", ticket_blob_sha256), ("base_sha", base_sha),
            ("profile_sha256", profile_sha256),
            ("acceptance_map_sha256", acceptance_map_sha256),
        ):
            if value in (None, ""):
                continue
            current = getattr(self, name)
            if current and current != value:
                raise ic.IdentityError(
                    f"stale reuse: {name} changed {current!r} -> {value!r}")
            setattr(self, name, str(value))
        if round_no is not None:
            if self.round_no and self.round_no != int(round_no):
                raise ic.IdentityError(
                    f"stale reuse: round_no changed {self.round_no} -> {round_no}")
            self.round_no = int(round_no)
        if leg is not None:
            if self.leg is not None and self.leg != int(leg):
                raise ic.IdentityError(
                    f"stale reuse: leg changed {self.leg} -> {leg}")
            self.leg = int(leg)
        self.updated_at = time.time()


def _state_path(state_dir):
    return Path(state_dir) / OBSERVER_STATE_FILE


def _lock_path(state_dir):
    return Path(state_dir) / "observer.lock"


@contextlib.contextmanager
def _state_lock(state_dir, *, worker=False):
    """A cross-process lock for the atomic state write (never a round lock)."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = state_dir / "worker.lock" if worker else _lock_path(state_dir)
    fd = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX)
    except ImportError:  # pragma: no cover - non-POSIX fallback
        pass
    try:
        yield
    finally:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
        except ImportError:  # pragma: no cover
            pass
        os.close(fd)


def _write_state(state_dir, state: ObserverState):
    state_dir = Path(state_dir)
    with _state_lock(state_dir):
        ic._write_json_atomic(_state_path(state_dir), state.to_dict())


def _read_state(state_dir) -> Optional[ObserverState]:
    path = _state_path(state_dir)
    if not Path(path).is_file():
        return None
    try:
        return ObserverState.from_dict(ic._read_json_strict(path))
    except (ValueError, TypeError) as exc:
        raise ic.PackError("invalid observer state, reconciliation required") from exc


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------

class IsolationPolicy:
    """The host-side boundary that must deny candidate tools the private bundle.

    The runtime proves it *before* any authoring or execution.  The default
    refuses: without a proof, hidden execution is ``NOT RUN`` with the missing
    isolation named, never a claim of secrecy based on file mode bits alone.
    """

    def prove_candidate_denied(self, private_dir, candidate_paths) -> tuple[bool, str]:
        return False, "no runtime isolation proof is configured"


class RuntimeIsolation(IsolationPolicy):
    """An isolated adapter for runtimes that do prove the boundary.

    *prove* is an injected callable ``(private_dir, candidate_paths) ->
    (bool, reason)``.  A positive answer means candidate tools are denied access
    to *private_dir*; a negative answer is a named refusal.
    """

    def __init__(self, prove: Callable[[Path, Iterable[Path]], tuple[bool, str]]):
        self._prove = prove

    def prove_candidate_denied(self, private_dir, candidate_paths) -> tuple[bool, str]:
        try:
            ok, reason = self._prove(Path(private_dir), [Path(p) for p in candidate_paths])
        except Exception as exc:  # noqa: BLE001 — a broken proof is a refusal
            return False, f"isolation proof raised: {exc}"
        if not isinstance(ok, bool):
            return False, "isolation proof did not answer a boolean"
        return ok, str(reason or "")


def check_isolation(private_dir, candidate_paths, policy: Optional[IsolationPolicy] = None):
    """True only when *policy* proves candidate tools are denied *private_dir*.

    Also refuses when *private_dir* overlaps a candidate workspace in either
    direction: a candidate inside the private directory can read it just as
    surely as a private directory inside the candidate. File mode bits are not
    isolation when contestant processes share the host UID.
    """
    private_dir = Path(private_dir).resolve()
    candidate_paths = [Path(p).resolve() for p in candidate_paths]
    for candidate in candidate_paths:
        if private_dir.is_relative_to(candidate) or candidate.is_relative_to(private_dir):
            return False, f"private and candidate workspace overlap at {candidate}"
    policy = policy or IsolationPolicy()
    ok, reason = policy.prove_candidate_denied(private_dir, candidate_paths)
    if not ok:
        return False, reason or "candidate tools can read the private bundle"
    return True, reason


# ---------------------------------------------------------------------------
# Sanitized rework message
# ---------------------------------------------------------------------------

_ACCEPTANCE_FMT = re.compile(r"^[^\x00-\x1f\x7f]{1,200}$")


def _sanitize_acceptance(value) -> str:
    text = str(value or "").strip()
    if not _ACCEPTANCE_FMT.match(text):
        return "the acceptance check"
    return text[:200]


def _sanitize_summary(value) -> str:
    """A short public-contract mismatch summary, never a probe-supplied detail."""
    text = str(value or "").strip().replace("\n", " ").replace("\r", " ")
    return (text[:200] + "…") if len(text) > 200 else text


def rework_message(acceptance_id: str, summary: str = "") -> str:
    """The one sanitized rework prompt sent to a candidate.

    Carries only the Acceptance ID and a short public-contract mismatch summary
    derived from the public Acceptance wording.  Probe source, pack path, secret
    inputs and raw artifact contents never appear here.
    """
    aid = _sanitize_acceptance(acceptance_id)
    text = (
        f"The public requirement for Acceptance {aid!r} fails against your commit. "
        "Make the public behaviour of that acceptance hold."
    )
    summary = _sanitize_summary(summary)
    if summary:
        text += f" Expected: {summary}"
    return text


# ---------------------------------------------------------------------------
# Rework eligibility
# ---------------------------------------------------------------------------

def rework_eligible(comparison, pack, candidate_name, *,
                    require_reproducible=True):
    """The (acceptance_id, summary) pairs a FAIL candidate may be reworked on.

    A candidate may be reworked only when the exact approved pack is unchanged
    (checked by the caller), the failing check cites an explicit Acceptance ID,
    and the result is reproducible against that candidate SHA.  ``ERROR``,
    ``NOT RUN``, a timeout, malformed output and an ambiguous Acceptance mapping
    never yield a rework.
    """
    if not isinstance(comparison, Mapping) or pack is None:
        return []
    candidate = _comparison_candidate(comparison, candidate_name)
    if candidate is None or candidate.get("status") != "FAIL":
        return []
    # A probe that errored, timed out or was not run is never rework material:
    # the pack/infrastructure owns it, not the candidate.  Only a reproducible
    # FAIL cell (real verdict bound to the candidate SHA) counts.
    for probe in candidate.get("probes", []):
        if probe.get("status") not in ("PASS", "FAIL"):
            return []
    by_check = {}
    for probe in pack.probes:
        for check in probe.checks:
            by_check[(probe.id, check.id)] = check.acceptance_ids
    # The comparison rows are the authoritative per-check verdicts for the
    # candidate, and they bind to the exact candidate SHA.
    found = []
    seen = set()
    for row in comparison.get("rows", []):
        if not row.get("artifact_id", "").endswith(f":{candidate_name}:{candidate['commit']}"):
            continue
        if row.get("candidate") != "FAIL":
            continue
        check_id = row.get("check")
        if not check_id:
            continue
        probe_id = row.get("probe_id")
        if not probe_id and len(pack.probes) == 1:
            probe_id = pack.probes[0].id
        if row.get("artifact_id") != f"bb:{pack.pack_id}:{probe_id}:{candidate_name}:{candidate['commit']}":
            continue
        ids = [item for item in by_check.get((probe_id, check_id), []) if item]
        if len(ids) != 1:
            # Ambiguous / unmapped: never blame the candidate.
            continue
        aid = ids[0]
        if aid in seen:
            continue
        seen.add(aid)
        found.append((aid, _sanitize_summary(
            f"Acceptance {aid} is not met by the candidate commit.")))
    return found


def _comparison_candidate(comparison, candidate_name):
    for candidate in comparison.get("candidates", []):
        if candidate.get("name") == candidate_name:
            return candidate
    return None


# ---------------------------------------------------------------------------
# The observer
# ---------------------------------------------------------------------------

@dataclass
class ObserverInputs:
    """Everything the observer needs, injected so tests never touch a provider."""

    target: Path
    state_path: Path
    private_dir: Path
    acceptance_map: Path
    ticket_path: str
    contract: Any = ""
    profile: Any = None
    author_call: Optional[Callable] = None
    reviewer_call: Optional[Callable] = None
    approval_store: Any = None
    runner_queue: Any = None
    isolation: Optional[IsolationPolicy] = None
    roster: Any = None
    rework_budget: int = 1
    require_reproducible: bool = True
    timeout_scale: float = 1.0
    sleep: Callable[[float], None] = time.sleep
    log_path: Optional[Path] = None


class BlackBoxObserver:
    """One blinded observer for one round/leg.

    Injected pieces: an *event source* (an iterable of contest-log lines, used
    only for low-latency wakeups), a *state reader* (callable returning the
    validated ``RoundState``), an *isolation* policy, model callables, an
    operator *approval store* and a runner *rework queue*.  Every transition is
    journaled idempotently and resumes from ``state.json`` and the atomic pack
    artifacts.
    """

    def __init__(self, inputs: ObserverInputs, *, event_source=None,
                 state_reader=None, approval_store=None):
        self.inputs = inputs
        self.event_source = event_source
        self.state_reader = state_reader or self._read_round_state
        self.approval_store = approval_store or inputs.approval_store
        self.state_dir = inputs.private_dir
        self._state = _read_state(self.state_dir) or ObserverState(
            round_no=0, rework_budget=max(0, inputs.rework_budget), target=str(inputs.target.resolve()),
            state_path=str(inputs.state_path))

    # -- state helpers ------------------------------------------------------

    @property
    def state(self) -> ObserverState:
        return self._state

    def _read_round_state(self):
        from tools.contest.runner import RoundState
        path = self.inputs.state_path
        data = ic._read_json_strict(path)
        return RoundState.from_dict(dict(data))

    def _save(self):
        _write_state(self.state_dir, self._state)

    def _set_stage(self, stage, *, reason=""):
        self._state.stage = stage
        if stage in (STAGE_AWAITING_APPROVAL, STAGE_PACK_REVIEW_REQUIRED):
            self._state.pending_model = ""
        if reason:
            self._state.reason = reason
        self._state.updated_at = time.time()
        self._save()

    def _model_call(self, role, call):
        """Journal model intent. Retry a failed transport once, never a verdict."""
        def ask(prompt):
            if self._state.pending_model:
                raise ic.PackError("interrupted model operation requires reconciliation")
            self._state.pending_model = role
            self._save()
            for attempt in range(2):
                try:
                    reply = call(prompt)
                except Exception:
                    if attempt:
                        raise
                    continue
                if isinstance(reply, str) and reply.strip():
                    return reply
            return ""
        return ask

    def _pin_round(self, state):
        from tools.contest.runner import RoundState
        if not isinstance(state, RoundState):
            state = RoundState.from_dict(dict(state))
        target = self.inputs.target.resolve()
        profile, problems = ic.verify_identity(target, state.base_sha, state)
        if problems:
            raise ic.IdentityError("invalid or unverified round profile")
        if self._state.round_no and self._state.leg != state.leg:
            raise ic.IdentityError("round leg changed")
        if self.inputs.ticket_path and self.inputs.ticket_path != ic._expected_ticket_rel(state, target):
            raise ic.IdentityError("round ticket changed")
        if not ic._expected_ticket_blob(state, target):
            raise ic.IdentityError("missing committed ticket")
        self.inputs.profile = profile
        if self.inputs.roster is not None:
            config = self.inputs.roster
            if not isinstance(config, ContestConfig):
                config = self.inputs.roster = load_roster(config)
            digest = _roster_digest(config)
            if self._state.roster_digest and digest != self._state.roster_digest:
                raise ic.IdentityError("review or entrant identity changed")
            actual = {identity.key for identity in ic.entrants_from_state(state)}
            expected = {(e.key[0], "", e.key[2]) for e in ic.entrants_from_config(config)}
            if actual != expected:
                raise ic.IdentityError("state entrants differ from roster")
            self._state.roster_digest = digest
        elif self._state.roster_digest:
            raise ic.IdentityError("missing pinned roster")
        self._state.pin(
            round_no=state.round_no, leg=state.leg, target=str(target),
            git_common_dir=ic._common_dir(target),
            state_path=str(self.inputs.state_path),
            ticket_path=ic._expected_ticket_rel(state, target),
            ticket_blob_sha256=ic._expected_ticket_blob(state, target),
            base_sha=state.base_sha,
            profile_sha256=state.profile_sha256 or "",
            acceptance_map_sha256=self._acceptance_digest(),
        )
        self._save()

    def _acceptance_digest(self) -> str:
        _ids, digest = ic.load_acceptance_map(self.inputs.acceptance_map)
        return digest

    # -- the step machine ---------------------------------------------------

    def step(self) -> ObserverState:
        # Serialize observers for this revision only. Neither the round lock
        # nor the short state-file lock is held during external operations.
        try:
            private = self.state_dir.resolve()
            protected = (self.inputs.target, self.inputs.state_path.parent)
            if any(private.is_relative_to(path.resolve())
                   or path.resolve().is_relative_to(private) for path in protected):
                raise ic.IdentityError("private directory overlaps target or round output")
            snapshot = self.state_reader()
            if any(private.is_relative_to(path.resolve())
                   or path.resolve().is_relative_to(private)
                   for path in self._candidate_paths(snapshot)):
                raise ic.IdentityError("private directory overlaps a candidate")
            with _state_lock(self.state_dir, worker=True):
                self._state = _read_state(self.state_dir) or self._state
                try:
                    return self._advance(snapshot)
                except Exception as exc:
                    self._set_stage(STAGE_PACK_REVIEW_REQUIRED,
                                    reason=f"observer operation failed ({type(exc).__name__})")
        except Exception as exc:
            self._state.stage = STAGE_NOT_RUN
            self._state.reason = f"observer preflight refused ({type(exc).__name__})"
        return self._state

    def _advance(self, round_state) -> ObserverState:
        """One reconcile + advance.  Never raises into a round.

        Reads the validated round state, then performs the single next pending
        action the stage says is due.  Duplicate events never repeat a completed
        operation because each stage is journaled before the work and completed
        atomically.
        """
        state = self._state
        if state.terminal and state.stage != STAGE_COMPLETE:
            return state
        if state.stage == STAGE_COMPLETE:
            # A later rework may have replaced a READY SHA since the previous
            # process exited. Reconcile from the validated cell cache.
            state.stage = STAGE_RUNNING
        try:
            self._pin_round(round_state)
        except Exception as exc:  # noqa: BLE001 — fail open to a named refusal
            state.stage = STAGE_NOT_RUN
            state.reason = str(exc)
            state.updated_at = time.time()
            self._save()
            return state

        if state.stage != STAGE_WAITING and not self._isolated(round_state):
            return state
        if state.pack_digest:
            bundle = Path(state.pack_path)
            if (bundle.resolve().parent != self.state_dir.resolve()
                    or ic.pack_content_hash(bundle) != state.pack_digest):
                raise ic.ApprovalError("frozen pack changed")
        if state.stage in (STAGE_RUNNING, STAGE_REWORKING):
            approval = self._read_approval(Path(state.pack_path))
            if (not approval or approval.pinned_digest() != state.approval_digest
                    or approval.approver.canonical != state.approver
                    or approval.approved_at != state.approved_at):
                raise ic.ApprovalError("approval changed since the previous step")
        if state.stage == STAGE_WAITING:
            self._wait_for_ready(round_state)
        elif state.stage == STAGE_DRAFTING:
            self._draft(round_state)
        elif state.stage == STAGE_REVIEWING:
            self._review(round_state)
        elif state.stage == STAGE_AWAITING_APPROVAL:
            self._await_approval(round_state)
        elif state.stage == STAGE_RUNNING:
            self._run(round_state)
        elif state.stage == STAGE_REWORKING:
            self._rework(round_state)
        return self._state

    def _ready_candidates(self, round_state):
        """The verified READY entries, reconciled from state.json only."""
        try:
            eligible, skipped = ic.eligible_candidates(
                round_state, self.inputs.target)
        except Exception as exc:  # noqa: BLE001 — fail open
            return [], f"cannot reconcile candidates: {exc}"
        return eligible, skipped

    def _wait_for_ready(self, round_state):
        # No Git access to contestant workspaces until the pack is frozen.
        if not any(run.state.value == "READY" for run in round_state.agents):
            # Terminal round without a READY: end visibly, never call a model.
            if not any(not run.terminal for run in round_state.agents):
                self._set_stage(STAGE_NOT_RUN,
                                reason="round ended without a READY candidate")
            return
        # First READY: begin authoring.  The pack inputs come only from the
        # approved ticket blob, Acceptance map, base contract and profile.
        if not self._isolated(round_state):
            return
        self._set_stage(STAGE_DRAFTING)
        self._draft(round_state)

    def _isolated(self, round_state):
        ok, reason = check_isolation(self.state_dir, self._candidate_paths(round_state),
                                     self.inputs.isolation)
        self._state.isolated = ok
        self._state.isolation_reason = reason
        if not ok:
            self._set_stage(STAGE_NOT_RUN, reason="hidden execution refused: " + reason)
        return ok

    def _draft(self, round_state):
        if self._state.pack_digest:
            # Already drafted; a duplicate event just moves on.
            self._set_stage(STAGE_REVIEWING)
            return
        if self.inputs.author_call is None:
            self._set_stage(STAGE_NOT_RUN,
                            reason="missing author callable: no pack can be drafted")
            return
        try:
            ticket_bytes = self._ticket_blob_bytes()
        except Exception as exc:  # noqa: BLE001
            self._set_stage(STAGE_NOT_RUN, reason=f"cannot read ticket: {exc}")
            return
        ids = self._acceptance_ids()
        # Never overwrite an earlier revision or its approval.
        revision = self.state_dir / "bundle"
        if revision.exists():
            if not self._state.pack_path:
                raise ic.PackError("interrupted draft requires reconciliation")
            revision = Path(tempfile.mkdtemp(prefix="revision-", dir=self.state_dir))
        draft = ic.draft_pack(
            ticket_bytes, acceptance_ids=ids, contract=self.inputs.contract,
            profile=self.inputs.profile, llm_call=self._model_call("author", self.inputs.author_call),
            out=revision,
            base_sha=self._state.base_sha,
            ticket_sha=self._state.ticket_blob_sha256,
            target_profile_sha256=self._state.profile_sha256,
        )
        ic.require_acceptance_ids(ic.load_pack(draft.bundle), ids)
        self._state.pack_digest = ic.pack_content_hash(draft.bundle)
        self._state.pack_path = str(draft.bundle)
        self._state.pending_model = ""
        self._state.author = (ic.author_identity(self.inputs.roster).canonical
                              if self.inputs.roster else "injected")
        self._set_stage(STAGE_REVIEWING)
        self._review(round_state)

    def _review(self, round_state):
        bundle = Path(self._state.pack_path) if self._state.pack_path else None
        if bundle is None or not (bundle / ic.PACK_FILE).is_file():
            self._set_stage(STAGE_NOT_RUN, reason="no drafted bundle to review")
            return
        if (bundle / ic.REVIEW_FILE).is_file():
            review = ic.read_review(bundle / ic.REVIEW_FILE)
            if (review.pack_content_hash != self._state.pack_digest or review.verdict != "approve"
                    or review.findings or review.acceptance_map_sha256 != self._state.acceptance_map_sha256
                    or not review.reviewer or review.reviewer.key != self._reviewer_identity().key):
                raise ic.ApprovalError("saved review cannot authorize this pack")
            self._state.reviewer = review.reviewer.canonical
            self._set_stage(STAGE_AWAITING_APPROVAL)
            return
        if self.inputs.reviewer_call is None:
            self._set_stage(STAGE_PACK_REVIEW_REQUIRED,
                            reason="missing reviewer callable: pack review required")
            return
        try:
            ticket_bytes = self._ticket_blob_bytes()
            reviewer = self._reviewer_identity()
            review = ic.review_pack(
                bundle, self._model_call("reviewer", self.inputs.reviewer_call), ticket=ticket_bytes,
                acceptance_ids=self._acceptance_ids(), reviewer=reviewer,
                out=bundle / ic.REVIEW_FILE)
        except Exception as exc:  # noqa: BLE001
            self._set_stage(STAGE_PACK_REVIEW_REQUIRED,
                            reason=f"pack review required: {exc}")
            return
        if (review.pack_content_hash != self._state.pack_digest or review.verdict != "approve"
                or review.findings or review.acceptance_map_sha256 != self._state.acceptance_map_sha256):
            self._set_stage(STAGE_PACK_REVIEW_REQUIRED,
                            reason=f"pack review required: verdict={review.verdict}")
            return
        self._state.reviewer = review.reviewer.canonical if review.reviewer else ""
        self._set_stage(STAGE_AWAITING_APPROVAL)

    def _await_approval(self, round_state):
        bundle = Path(self._state.pack_path) if self._state.pack_path else None
        if bundle is None:
            self._set_stage(STAGE_NOT_RUN, reason="no bundle for approval")
            return
        approval = self._read_approval(bundle)
        if approval is None:
            # No probe runs before a matching human approval.
            return
        digest = getattr(approval, "pack_content_hash", "") or ""
        if digest != self._state.pack_digest:
            self._set_stage(STAGE_NOT_RUN,
                            reason="approval digest does not match the pack")
            return
        if getattr(approval, "approved_at", "") in (None, ""):
            self._set_stage(STAGE_NOT_RUN, reason="approval is not complete")
            return
        self._state.approval_digest = getattr(approval, "pinned_digest", lambda: "")()
        self._state.approver = getattr(approval.approver, "canonical", "") or ""
        self._state.approved_at = approval.approved_at
        self._set_stage(STAGE_RUNNING)
        self._run(round_state)

    def _run(self, round_state):
        bundle = Path(self._state.pack_path) if self._state.pack_path else None
        if bundle is None or not (bundle / ic.PACK_FILE).is_file():
            self._set_stage(STAGE_NOT_RUN, reason="no frozen pack to run")
            return
        eligible, skipped = self._ready_candidates(round_state)
        if isinstance(skipped, str) or any(e.get("state") == "READY" for e in skipped):
            self._set_stage(STAGE_NOT_RUN, reason="READY workspace verification failed")
            return
        if not eligible:
            active = any(not getattr(run, "terminal", True)
                         for run in round_state.agents)
            if not active:
                self._set_stage(STAGE_NOT_RUN, reason="no READY candidate ran")
            return
        try:
            summary = ic.run_blackbox(
                round_state, bundle, target=self.inputs.target,
                output=self._results_dir(), roster=self.inputs.roster,
                timeout_scale=self.inputs.timeout_scale,
                acceptance_map=self.inputs.acceptance_map)
        except Exception as exc:  # noqa: BLE001 — infrastructure problem, not a rework
            self._set_stage(STAGE_PACK_REVIEW_REQUIRED,
                            reason=f"pack run refused: {exc}")
            return
        if summary.get("status") != "RUN":
            self._set_stage(STAGE_NOT_RUN,
                            reason=summary.get("reason", "no run produced"))
            return
        self._state.result_digest = ic.sha256_bytes(ic.canonical_bytes(
            summary.get("comparison", {})))
        self._save()
        # Look for reproducible FAILs mapped to an Acceptance ID.
        comparison = summary.get("comparison", {})
        if any(c.get("status") not in ("PASS", "FAIL") for c in comparison.get("candidates", [])):
            self._set_stage(STAGE_NOT_RUN, reason="unavailable baseline or candidate evidence")
            return
        next_rework = self._find_rework(comparison, eligible, round_state)
        if next_rework is not None:
            self._state.candidate = next_rework["name"]
            self._state.candidate_sha = next_rework["sha"]
            self._state.rework_attempt = self._state.attempts.get(self._state.candidate, {}).get("count", 0)
            self._state.acceptance_id = next_rework["acceptance"]
            self._state.rework_summary = next_rework["summary"]
            self._set_stage(STAGE_REWORKING)
            return
        # A candidate READY after the last run is checked as soon as approval
        # completes; cells are reused by input digest, so only missing work runs.
        if self._pending_candidates(comparison, eligible):
            self._set_stage(STAGE_RUNNING)
            return
        # Stay RUNNING while other entrants are still working, so a later READY
        # is picked up; end only when the round is terminal and all are checked.
        if any(not run.terminal for run in round_state.agents):
            self._set_stage(STAGE_RUNNING)
            return
        self._set_stage(STAGE_COMPLETE, reason="all READY candidates checked")

    def _pending_candidates(self, comparison, eligible):
        done = {(c.get("name"), c.get("commit")) for c in comparison.get("candidates", [])}
        return any((e["name"], e["commit"]) not in done for e in eligible)

    def _find_rework(self, comparison, eligible, round_state):
        """A second independent observation must fail the exact same public check."""
        identities = {(entry["name"], entry["commit"]) for entry in eligible}
        for candidate in comparison.get("candidates", []):
            if candidate.get("status") != "FAIL":
                continue
            name, sha = candidate["name"], candidate["commit"]
            previous = self._state.attempts.get(name, {})
            if (previous.get("count", 0) >= self._state.rework_budget
                    or previous.get("sha") == sha):
                continue
            if (name, sha) not in identities:
                raise ic.IdentityError("stale comparison")
            pack = self._load_pack()
            pairs = rework_eligible(comparison, pack, name)
            if not pairs:
                raise ic.PackError("failure has no unambiguous Acceptance mapping")
            if self.inputs.runner_queue is None:
                continue
            # The confirmation directory is separate from the primary cache.
            # A restart may recover this confirmation, never the first result.
            output = self._results_dir() / "confirmations" / name / sha
            confirmation = ic.run_blackbox(
                round_state, Path(self._state.pack_path), target=self.inputs.target,
                output=output, roster=self.inputs.roster, only_candidate=(name, sha),
                timeout_scale=self.inputs.timeout_scale, acceptance_map=self.inputs.acceptance_map)
            second = confirmation.get("comparison", {})
            if confirmation.get("status") != "RUN" or not rework_eligible(second, pack, name):
                raise ic.PackError("candidate failure was not reproduced")
            def failures(report):
                return {row["check_id"] for row in report.get("rows", [])
                        if row["artifact_id"].endswith(f":{name}:{sha}")
                        and row["candidate"] == "FAIL" and row["base"] in ("PASS", "FAIL")}
            repeated = failures(comparison) & failures(second)
            for probe in pack.probes:
                for check in probe.checks:
                    check_id = f"bb:{pack.pack_id}:{probe.id}:{name}:{sha}#{check.id}"
                    if check_id in repeated and len(check.acceptance_ids) == 1:
                        aid = check.acceptance_ids[0]
                        return {"name": name, "sha": sha, "acceptance": aid,
                                "summary": self._acceptance_ids()[aid]}
            raise ic.PackError("repeated failure did not identify the same check")
        return None

    def _rework(self, round_state):
        """Enqueue an idempotent, digest-bound rework request for one candidate."""
        if self._state.rework_attempt >= self._state.rework_budget:
            self._set_stage(STAGE_RUNNING)
            return
        if self.inputs.runner_queue is None:
            self._set_stage(STAGE_PACK_REVIEW_REQUIRED,
                            reason="no runner rework queue: cannot rework")
            return
        if not self._state.candidate or not self._state.candidate_sha:
            self._set_stage(STAGE_RUNNING)
            return
        eligible, _ = ic.eligible_candidates(round_state, self.inputs.target)
        if not any((e["name"], e["commit"]) == (self._state.candidate, self._state.candidate_sha)
                   for e in eligible):
            self._set_stage(STAGE_RUNNING)
            return
        comparison = self._load_comparison()
        if ic.sha256_bytes(ic.canonical_bytes(comparison)) != self._state.result_digest:
            raise ic.PackError("rework evidence changed")
        aid = self._state.acceptance_id
        request = {
            "round": self._state.round_no,
            "leg": self._state.leg,
            "agent": self._state.candidate,
            "old_sha": self._state.candidate_sha,
            "pack_digest": self._state.pack_digest,
            "attempt": self._state.rework_attempt + 1,
            "acceptance_id": aid,
            "message": rework_message(aid, self._acceptance_ids()[aid]),
        }
        try:
            self.inputs.runner_queue.enqueue(request, round_state)
        except Exception as exc:  # noqa: BLE001
            self._set_stage(STAGE_PACK_REVIEW_REQUIRED,
                            reason=f"cannot enqueue rework: {exc}")
            return
        self._state.rework_attempt += 1
        self._state.attempts[self._state.candidate] = {
            "count": self._state.rework_attempt, "sha": self._state.candidate_sha}
        self._set_stage(STAGE_RUNNING)

    # -- helpers ------------------------------------------------------------

    def _candidate_paths(self, round_state):
        paths = []
        for run in getattr(round_state, "agents", []):
            ws = getattr(run, "workspace", None)
            if ws is not None and getattr(ws, "path", None):
                paths.append(Path(ws.path))
        return paths

    def _ticket_blob_bytes(self):
        from tools.contest import interface_check as _ic
        target = self.inputs.target
        blob = self._state.ticket_blob_sha256 or _ic._expected_ticket_blob(
            self.state_reader(), target)
        return subprocess.check_output(["git", "-C", str(target), "cat-file", "blob", blob])

    def _acceptance_ids(self):
        ids, digest = ic.load_acceptance_map(self.inputs.acceptance_map)
        if digest != self._state.acceptance_map_sha256:
            raise ic.IdentityError("acceptance map changed")
        return ids

    def _reviewer_identity(self):
        if isinstance(self.inputs.roster, ContestConfig):
            return ic.reviewer_identity(self.inputs.roster)
        if self.inputs.roster is not None:
            config = load_roster(self.inputs.roster)
            return ic.reviewer_identity(config)
        return ic.Identity("reviewer", "http://review.invalid", "reviewer")

    def _read_approval(self, bundle):
        path = bundle / ic.APPROVAL_FILE
        if self.approval_store is not None:
            approval = self.approval_store(self._state.pack_digest)
            if approval is not None:
                if approval.pack_content_hash != self._state.pack_digest:
                    raise ic.ApprovalError("approval store returned the wrong pack")
                if not path.exists():
                    ic.write_approval(path, approval)
        if not path.is_file():
            return None
        return ic.read_approval(path)

    def _results_dir(self):
        return self.inputs.private_dir / "results" / self._state.pack_digest

    def _load_comparison(self):
        path = self._results_dir() / ic.COMPARISON_JSON
        if not Path(path).is_file():
            return None
        try:
            return ic._read_json_strict(path)
        except ic.PackError:
            return None

    def _load_pack(self):
        bundle = Path(self._state.pack_path) if self._state.pack_path else None
        if bundle is None or not (bundle / ic.PACK_FILE).is_file():
            return None
        try:
            return ic.load_pack(bundle)
        except ic.PackError:
            return None

    # -- the loop -----------------------------------------------------------

    def _wait_for_event(self, interval):
        """A missed, rotated or truncated log only delays us until the next poll."""
        path = self.inputs.log_path
        if path is None:
            self.inputs.sleep(interval)
            return
        end = time.monotonic() + interval
        while time.monotonic() < end:
            try:
                with path.open("rb") as stream:
                    info = os.fstat(stream.fileno())
                    identity = (info.st_dev, info.st_ino)
                    previous, offset = getattr(self, "_log_cursor", (None, 0))
                    if previous != identity or info.st_size < offset:
                        offset = 0
                    stream.seek(max(offset, info.st_size - 65536))
                    data = stream.read(65536)
                    complete = data[:data.rfind(b"\n") + 1]
                    self._log_cursor = identity, stream.tell() - len(data) + len(complete)
                    if any(parse_contest_event(line.decode("utf-8", "replace"))
                           for line in complete.splitlines()):
                        return
            except OSError:
                pass
            self.inputs.sleep(max(0, min(0.25, end - time.monotonic())))

    def run(self, *, max_steps: Optional[int] = None, deadline: Optional[float] = None,
            idle_poll: float = 5.0) -> ObserverState:
        """Tail the event source and reconcile until terminal or the deadline.

        *event_source* may be an iterable of lines, an object with ``readlines``,
        a callable returning the next line or ``None``, or ``None`` (poll the
        state reader on a fixed interval).
        """
        if self._state.stage == STAGE_COMPLETE:
            return self.step()
        steps = 0
        source = self.event_source
        if source is None:
            while not self._state.terminal:
                self.step()
                steps += 1
                if max_steps is not None and steps >= max_steps:
                    break
                if deadline is not None and time.time() >= deadline:
                    break
                if not self._state.terminal:
                    self._wait_for_event(idle_poll)
            return self._state
        if callable(source) and not hasattr(source, "read") and not hasattr(source, "__iter__"):
            source = iter(_repeated(source))
        elif hasattr(source, "readlines"):
            source = iter(source.readlines())
        else:
            source = iter(source)
        for line in source:
            if self._state.terminal:
                break
            event = parse_contest_event(line)
            if event is None:
                continue
            self.step()
            steps += 1
            if max_steps is not None and steps >= max_steps:
                break
            if deadline is not None and time.time() >= deadline:
                break
        return self._state


def _repeated(callable_source):
    while True:
        line = callable_source()
        if line is None:
            break
        yield line


def observe_round(observer: BlackBoxObserver, **kwargs) -> ObserverState:
    """Convenience wrapper: run one observer to a terminal stage or the deadline."""
    return observer.run(**kwargs)


# ---------------------------------------------------------------------------
# Redacted status
# ---------------------------------------------------------------------------

def redacted_status(state: ObserverState) -> dict:
    """The secret-free status workflow 329 and the operator may read.

    Reveals only stage status and stable digests — never pack source, pack path,
    probe input or detailed output.
    """
    return {key: getattr(state, key) for key in REDACTED_KEYS
            if getattr(state, key, "") not in (None, "")}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _observer_state_arg(parser, *, require_state=False):
    parser.add_argument("--observer-dir", required=True, metavar="DIR",
                        help="the host-side private observer directory")


def add_observer_command(sub):
    """Register the standalone `observe` subcommands on the contest CLI parser."""
    observer = sub.add_parser(
        "observe",
        help="start or resume the blinded black-box observer",
        description="The host-side observer tails the contest log for wakeups, "
                    "reconciles the validated state.json, drafts and reviews a "
                    "contract-only pack, waits for a matching human approval, "
                    "then runs the frozen pack against every verified READY "
                    "candidate.",
    )
    obs_cmds = observer.add_subparsers(dest="obs_cmd", required=True)

    def guarded(function):
        def run(args):
            try:
                return function(args)
            except (ic.PackError, OSError, ValueError) as exc:
                print(f"blackbox observer: error: {exc}", file=os.sys.stderr)
                return 1
        return run

    def common(p):
        p.add_argument("--target", required=True, metavar="REPO")
        p.add_argument("--state", required=True, metavar="STATE.json OR DIR")
        p.add_argument("--observer-dir", required=True, metavar="DIR")
        p.add_argument("--acceptance-map", required=True, metavar="MAP.json")
        p.add_argument("--ticket-path", default=None, metavar="epic-tasks/NN.md")
        p.add_argument("--roster", default=None, metavar="contest.ini")
        p.add_argument("--isolation-check", type=Path, metavar="HOST_EXECUTABLE",
                       help="trusted host runtime verifier of the existing isolation boundary")
        p.add_argument("--contract", default=None, metavar="FILE")
        p.add_argument("--profile", default=None, metavar="FILE")
        p.add_argument("--log", default=None, metavar="contest.log",
                       help="the human-readable contest log to tail for wakeups")
        p.add_argument("--rework-budget", type=int, default=1)
        p.add_argument("--idle-poll", type=float, default=5.0)
        p.add_argument("--max-steps", type=int, default=None)
        p.add_argument("--json", action="store_true")

    start = obs_cmds.add_parser("start", help="start or resume observation")
    common(start)
    start.set_defaults(func=guarded(cmd_observer_start))

    status = obs_cmds.add_parser("status", help="print the redacted observer status")
    status.add_argument("--state", "--observer-dir", dest="observer_dir", required=True,
                        metavar="OBSERVER_STATE.json OR DIR",
                        help="observer.state.json path or its private host directory")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=guarded(cmd_observer_status))

    approve = obs_cmds.add_parser("approve", help="submit a digest-bound approval")
    approve.add_argument("--state", "--observer-dir", dest="observer_dir", required=True,
                         metavar="OBSERVER_STATE.json OR DIR",
                         help="observer.state.json path or its private host directory")
    approve.add_argument("--actor", "--approver", dest="approver", required=True,
                         metavar="IDENTITY", help="human actor approving the exact digest")
    approve.add_argument("--digest", required=True, metavar="SHA256",
                         help="the reviewed pack digest to approve")
    approve.add_argument("--round", type=int, default=None)
    approve.add_argument("--roster", default=None, metavar="contest.ini")
    approve.add_argument("--entrants", default=None, metavar="idents.json")
    approve.add_argument("--json", action="store_true")
    approve.set_defaults(func=guarded(cmd_observer_approve))

    # `start` is idempotent and restores the persisted observer state, so
    # `resume` is an explicit spelling for the same reconciliation path.
    resume = obs_cmds.add_parser("resume", help="resume observation from persisted state")
    common(resume)
    resume.set_defaults(func=guarded(cmd_observer_start))
    return observer


def _observer_dir_from_arg(value):
    """Accept either the private directory or its observer.state.json path."""
    path = Path(value)
    if path.name == OBSERVER_STATE_FILE:
        return path.parent
    return path


def _observer_from_args(args, *, require_author=True):
    target = Path(args.target).resolve()
    state_path = Path(args.state)
    if state_path.is_dir():
        state_path = state_path / "state.json"
    private_dir = Path(args.observer_dir).resolve()
    acceptance_map = Path(args.acceptance_map)
    isolation = None
    if args.isolation_check:
        verifier = args.isolation_check.resolve(strict=True)

        def verify(private, candidates):
            # The host provides this adapter. Never discover it in a target,
            # contestant checkout, or pack supplied by an author.
            if any(verifier.is_relative_to(path.resolve()) for path in
                   [target, state_path.parent, private, *candidates]):
                return False, "verifier is not on the host"
            result = subprocess.run(
                [str(verifier)], input=ic.canonical_bytes({
                    "private_dir": str(private), "target": str(target),
                    "state": str(state_path.resolve()), "workspaces": list(map(str, candidates))}),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10,
                cwd=verifier.parent, env=ic._minimal_env({}, False))
            if result.returncode or result.stdout.strip() != b"ISOLATED":
                return False, "host runtime cannot prove isolation"
            return True, ""

        isolation = RuntimeIsolation(verify)
    if args.profile:
        state = ic._resolve_state(state_path)
        if ic.sha256_file(Path(args.profile)) != state.profile_sha256:
            raise ic.IdentityError("profile differs from pinned profile")
    inputs = ObserverInputs(
        target=target,
        state_path=state_path,
        private_dir=private_dir,
        acceptance_map=acceptance_map,
        ticket_path=args.ticket_path or "",
        isolation=isolation,
        contract=Path(args.contract).read_text(encoding="utf-8") if args.contract else "",
        log_path=Path(args.log) if args.log else None,
        roster=load_roster(args.roster) if args.roster else None,
        rework_budget=args.rework_budget,
    )
    return BlackBoxObserver(inputs, approval_store=None), target, state_path


def _roster_digest(config: ContestConfig) -> str:
    author = ic.author_identity(config)
    reviewer = ic.reviewer_identity(config)
    entrants = ic.entrants_from_config(config)
    ic._require_distinct(reviewer, author)
    ic._require_distinct(reviewer, *entrants)
    return ic.sha256_bytes(ic.canonical_bytes({
        "author": author.key, "reviewer": reviewer.key,
        "entrants": sorted(e.key for e in entrants)}))


def _wire_models(inputs: ObserverInputs, config: ContestConfig) -> None:
    """Resolve the actual profile names, including the host's local overrides."""
    from tools.contest.draft import llm_call_for
    author = config.draft_llm_profile or config.gate_llm_profile
    reviewer = config.blackbox_review_llm_profile
    if not (author and reviewer):
        return
    inputs.author_call = llm_call_for(ic._profile_settings(config, author),
                                      system="Author a public black-box test pack. Return strict JSON only.")
    inputs.reviewer_call = llm_call_for(ic._profile_settings(config, reviewer),
                                        system="Independently review this pack. Return strict JSON only.")


def cmd_observer_start(args):
    observer, _target, _state = _observer_from_args(args)
    config = observer.inputs.roster
    if config is not None:
        _wire_models(observer.inputs, config)
    from tools.contest.runner import RunnerReworkQueue
    observer.inputs.runner_queue = RunnerReworkQueue(
        observer.state_dir / "rework.json", budget=observer.inputs.rework_budget)
    state = observer.run(max_steps=args.max_steps,
                         idle_poll=args.idle_poll)
    if args.json:
        print(ic.canonical_json(redacted_status(state)))
    else:
        print(f"observer {state.stage} round={state.round_no or '-'} "
              f"pack={state.pack_digest[:12] if state.pack_digest else '-'}")
    return 0 if state.stage == STAGE_COMPLETE else 2


def cmd_observer_status(args):
    observer_dir = _observer_dir_from_arg(args.observer_dir)
    state = _read_state(observer_dir)
    if state is None:
        print("observer: no state under " + str(observer_dir), file=os.sys.stderr)
        return 1
    if args.json:
        print(ic.canonical_json(redacted_status(state)))
    else:
        print(f"stage={state.stage} round={state.round_no or '-'} "
              f"pack={state.pack_digest[:12] if state.pack_digest else '-'} "
              f"approval={state.approval_digest[:12] if state.approval_digest else '-'}")
    return 0


def cmd_observer_approve(args):
    """Submit a digest-bound human approval with an actor for the exact pack."""
    observer_dir = _observer_dir_from_arg(args.observer_dir)
    state = _read_state(observer_dir)
    if state is None:
        print("observer: no state under " + str(observer_dir), file=os.sys.stderr)
        return 1
    bundle = Path(state.pack_path) if state.pack_path else None
    if bundle is None or not (bundle / ic.PACK_FILE).is_file():
        raise ic.ApprovalError("no pack to approve")
    if state.stage != STAGE_AWAITING_APPROVAL or not state.pack_digest:
        raise ic.ApprovalError("observer is not awaiting approval")
    if args.round is not None and args.round != state.round_no:
        raise ic.ApprovalError("approval round differs from the observed round")
    if bundle.resolve().parent != observer_dir.resolve() or ic.pack_content_hash(bundle) != state.pack_digest:
        raise ic.ApprovalError("bundle changed since review")
    if args.digest != state.pack_digest:
        raise ic.ApprovalError("--digest does not match the observed pack digest")
    review_file = bundle / ic.REVIEW_FILE
    if not review_file.is_file():
        raise ic.ApprovalError("the pinned review is missing")
    config = None
    if getattr(args, "roster", None):
        try:
            config = load_roster(args.roster)
        except Exception as exc:  # noqa: BLE001 — fail open to a named refusal
            raise ic.IdentityError(f"cannot load roster: {exc}") from exc
    author = None
    reviewer = None
    if config is not None:
        with contextlib.suppress(ic.IdentityError):
            author = ic.author_identity(config)
        with contextlib.suppress(ic.IdentityError):
            reviewer = ic.reviewer_identity(config)
    entrants = None
    if args.entrants:
        entrants = ic._identity_list(args.entrants)
    elif config is not None:
        entrants = ic._entrants_from_roster(config)
    if author is None:
        raise ic.IdentityError("approval requires the author identity (--roster)")
    if reviewer is None:
        raise ic.IdentityError("approval requires the reviewer identity (--roster)")
    if state.roster_digest != _roster_digest(config):
        raise ic.IdentityError("approval roster changed since review")
    review = ic.read_review(review_file)
    if (reviewer.canonical != state.reviewer or not review.reviewer
            or reviewer.key != review.reviewer.key or review.pack_content_hash != state.pack_digest
            or review.acceptance_map_sha256 != state.acceptance_map_sha256):
        raise ic.ApprovalError("review changed since observation")
    if not entrants or {e.key for e in entrants} != {e.key for e in ic.entrants_from_config(config)}:
        raise ic.ApprovalError("approval entrants differ from roster")
    pins = {
        "round_no": state.round_no,
        "target": state.target,
        "git_common_dir": state.git_common_dir,
        "ticket_path": state.ticket_path,
        "acceptance_map_sha256": state.acceptance_map_sha256,
        "ticket_blob_sha256": state.ticket_blob_sha256,
        "base_sha": state.base_sha,
        "target_profile_sha256": state.profile_sha256,
    }
    approver = ic.parse_identity(args.approver, name="approver")
    approval = ic.approve_pack(bundle, approver, author=author, reviewer=reviewer,
                               entrants=entrants, pins=pins, require_complete=True, write=False)
    # The observer owns its journal. Approval only publishes an atomic record.
    if approval.pack_content_hash != args.digest:
        raise ic.ApprovalError("pack changed before approval")
    with _state_lock(observer_dir):
        current = _read_state(observer_dir)
        if not current or current.stage != STAGE_AWAITING_APPROVAL or current.pack_digest != args.digest:
            raise ic.ApprovalError("observer changed before approval")
        path = bundle / ic.APPROVAL_FILE
        if path.exists():
            previous = ic.read_approval(path)
            if previous.pinned_digest() != approval.pinned_digest() or previous.approver.key != approver.key:
                raise ic.ApprovalError("a different approval already exists")
            approval = previous
        else:
            ic.write_approval(path, approval)
    if args.json:
        print(ic.canonical_json({"ok": True, "approval_digest": approval.pinned_digest(),
                                 "pack_digest": state.pack_digest}))
    else:
        print(f"approved pack={state.pack_digest[:12]} by {approver.canonical}")
    return 0
