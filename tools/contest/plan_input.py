"""tools/contest/plan_input.py — WORKFLOW-2B: prepare one Auto plan task for review.

The operator may already have run ``--auto`` (or ``--auto ... --dry-run``)
against a target repo, so ``.agent/plan.json`` and ``IMPROVEMENTS.md`` hold a
finished plan.  Instead of starting another planning run or a Kilo session, the
contest can import *one* selected plan task and hand its verified evidence to a
ticket author and an independent reviewer.  This module is that read-only
preflight; it must work before ``tools/contest/workflow.py`` exists (ticket 330
owns dispatch, approval and persistence).

Public surface::

    from tools.contest.plan_input import (
        PlanTaskResult, Refusal, prepare_plan_task, list_eligible_tasks,
    )

    result = prepare_plan_task(
        target="REPO", source_commit="SHA", plan_path="REPO/.agent/plan.json",
        task_id="AUTO-T1", config=cfg,
    )
    # result.ok      — bool
    # result.evidence — PlanTaskEvidence (JSON-serialisable) when ok
    # result.refusal — Refusal (kind, reason) when not ok

Fail-open throughout, exactly as the rest of the contest: an absent plan, a
malformed config key, a missing or stale collect cache and a broken artifact all
degrade to "no collect data" and never raise into a run.  Nothing here writes to
the target: the plan, the emission marker, ``progress.json``, the collect
artifacts and the backlog are all read-only.  The source is checked through a
disposable ``git archive`` export of the exact source commit, so the target's
working tree is never consulted for existence and never modified.

The saved plan alone cannot establish the historical source SHA or prove an
earlier model verdict, so the evidence record records the source SHA, the plan
digest and the *current* Gate 1 outcome — not a claim about what a previous run
believed.
"""

from __future__ import annotations

import configparser
import hashlib
import io
import json
import logging
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

from tools.auto.architect import CandidateTask
from tools.contest.interface_check import canonical_json

logger = logging.getLogger(__name__)

__all__ = [
    "EVIDENCE_VERSION",
    "EXIT_OK",
    "EXIT_NO_READY",
    "EXIT_INVALID",
    "Gate1Outcome",
    "PlanTaskEvidence",
    "PlanTaskResult",
    "Refusal",
    "SourceExcerpt",
    "list_eligible_tasks",
    "prepare_plan_task",
    "sha256_text",
]

#: The evidence schema version. Bump it whenever the record's shape changes, so
#: a reviewer pinned to an older record cannot be asked to judge a new one.
EVIDENCE_VERSION = 1

#: Marker content that means the plan emission completed.
_EMISSION_COMPLETE = "complete"

#: Marker content that means the emission began but never finished.
_EMISSION_STARTED = "started"

#: Maximum characters of one cited source excerpt carried in the evidence.
EXCERPT_BUDGET = 4000

#: Maximum lines of context around a cited line range, when no range is cited.
EXCERPT_CONTEXT_LINES = 60

#: Exit-code split shared with ``cmd_plan_check``.
EXIT_OK, EXIT_NO_READY, EXIT_INVALID = 0, 2, 1

#: Refusal kinds whose cause is a broken input (bad plan, bad config, path
#: escape) rather than "no eligible task": these are exit 1, not exit 2.
_INVALID_KINDS = frozenset({
    "malformed_plan", "duplicate_keys", "duplicate_task_id",
    "malformed_task", "path_escape", "wrong_target", "snapshot_changed",
    "invalid_input", "config_error",
})


@dataclass(frozen=True)
class Refusal:
    """A named refusal from :func:`prepare_plan_task` / :func:`list_eligible_tasks`.

    ``kind`` is the machine-readable category (``no_plan``, ``partial_emission``,
    ``task_not_eligible``, ``inconclusive``, ...); ``reason`` is the one
    human-readable sentence ``plan-check`` and ``draft --plan-task`` print.
    """

    kind: str
    reason: str

    @property
    def invalid_input(self) -> bool:
        """Whether this refusal is a broken input (exit 1) rather than a plan
        with no eligible task (exit 2)."""
        return self.kind in _INVALID_KINDS

    def to_dict(self) -> dict:
        return {"kind": self.kind, "reason": self.reason}


@dataclass(frozen=True)
class Gate1Outcome:
    """The verdict of one Gate 1 run over a single plan task.

    Produced by the injectable *verify* callable :func:`prepare_plan_task`
    takes.  ``accepted`` is Gate 1's own verdict (the candidate passed both
    existence and presence checks).  ``technical`` is ``True`` when the outcome
    is a call/parse failure rather than a model verdict — it is *inconclusive*,
    never a rejection.  ``presence_skipped`` is ``True`` when Stage B did not
    run (``[gate1] skip_llm`` or a non-code ``task_mode``), so ``accepted`` is
    only an existence pass and never proof the defect is present.  ``stage`` and
    ``reason`` are Gate 1's own, verbatim.
    """

    accepted: bool
    stage: str = ""
    reason: str = ""
    technical: bool = False
    presence_skipped: bool = False
    presence_skip_reason: str = ""
    collect_used: bool = False
    collect_fresh: bool = False
    collect_status: str = "absent"


@dataclass(frozen=True)
class SourceExcerpt:
    """One bounded excerpt of a cited source file, with its own line numbers.

    ``path`` is repo-relative; ``line_start``/``line_end`` are 1-based lines of
    the excerpt in the source file (the cited range when one was given, else a
    bounded window around it); ``text`` is at most ``EXCERPT_BUDGET`` chars and
    ``truncated`` says whether it was cut.  ``blob_id`` is the Git blob SHA of
    the file at the source commit, or ``""`` when the file is missing there.
    """

    path: str
    line_start: int
    line_end: int
    text: str
    truncated: bool
    blob_id: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class PlanTaskEvidence:
    """The versioned, JSON-serialisable evidence record for one plan task.

    Everything the contest ticket author and the independent reviewer need to
    judge whether the task is a real defect: the canonical target and common
    directory, the source SHA and plan digest the task was read from, the task
    itself (goal, title, instruction, targets, citations, dependencies,
    acceptance), the Gate 1 outcome and reason, the presence-check disposition,
    whether fresh collect facts were used, the cited Git blob IDs and bounded
    source excerpts.  No credentials, no raw config, no unrelated tasks and no
    candidate data ever appear here.
    """

    version: int = EVIDENCE_VERSION
    canonical_target: str = ""
    common_dir: str = ""
    source_sha: str = ""
    plan_sha256: str = ""
    plan_path: str = ""
    task_id: str = ""
    task_digest: str = ""
    goal: str = ""
    title: str = ""
    instruction: str = ""
    target_files: tuple = field(default_factory=tuple)
    cited_locations: tuple = field(default_factory=tuple)
    dependencies: tuple = field(default_factory=tuple)
    dependency_snapshot: dict = field(default_factory=dict)
    acceptance_check: str = ""
    gate1_outcome: str = ""          # confirmed | rejected | inconclusive | skipped
    gate1_stage: str = ""
    gate1_reason: str = ""
    presence_skipped: bool = False
    presence_skip_reason: str = ""
    collect_used: bool = False
    collect_fresh: bool = False
    collect_status: str = "absent"
    blob_ids: tuple = field(default_factory=tuple)
    excerpts: tuple = field(default_factory=tuple)
    new_file_exemption: bool = False
    exemption_note: str = ""

    def to_dict(self) -> dict:
        """The canonical, JSON-serialisable record (sorted keys, no NaN)."""
        payload = asdict(self)
        payload["target_files"] = list(self.target_files)
        payload["cited_locations"] = [
            c if isinstance(c, dict) else asdict(c) for c in self.cited_locations
        ]
        payload["dependencies"] = list(self.dependencies)
        payload["dependency_snapshot"] = dict(self.dependency_snapshot)
        payload["blob_ids"] = list(self.blob_ids)
        payload["excerpts"] = [
            e.to_dict() if hasattr(e, "to_dict") else dict(e) for e in self.excerpts
        ]
        return payload

    @property
    def digest(self) -> str:
        """SHA-256 of the canonical record — the digest the author and the
        reviewer both pin, so a changed record cannot be re-interpreted."""
        return sha256_text(canonical_json(self.to_dict()))


@dataclass(frozen=True)
class PlanTaskResult:
    """The outcome of :func:`prepare_plan_task`: evidence or a refusal."""

    ok: bool
    evidence: Optional[PlanTaskEvidence] = None
    refusal: Optional[Refusal] = None

    def to_dict(self) -> dict:
        if self.ok:
            return {"ok": True, "evidence": self.evidence.to_dict()}
        return {"ok": False, "refusal": self.refusal.to_dict()}


def sha256_text(text: str) -> str:
    """SHA-256 hex digest of a UTF-8 string."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_rel(rel: str) -> bool:
    """Whether *rel* is a repo-relative path: no absolute prefix, no ``..``."""
    if not isinstance(rel, str) or not rel.strip():
        return False
    return not rel.startswith("/") and ".." not in rel.split("/")


def _git(repo: Path, *args: str) -> tuple[int, str, str]:
    """``git <args>`` in *repo* as ``(returncode, stdout, stderr)`` — never raises.

    A git that cannot be run at all comes back as a non-zero code with the
    reason, so a broken environment is a refusal the operator can read, not an
    exception in the preflight.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _git_out(repo: Path, *args: str) -> str:
    """``git <args>``'s stdout, stripped; ``""`` on any failure."""
    code, out, _err = _git(repo, *args)
    return out.strip() if code == 0 else ""


def _is_git_repo(repo: Path) -> bool:
    return bool(_git_out(repo, "rev-parse", "--is-inside-work-tree"))


def _resolve_commit(repo: Path, source_commit: str) -> str:
    """*source_commit* as a full SHA in *repo*, or ``""`` when it does not resolve."""
    return _git_out(repo, "rev-parse", "--verify", f"{source_commit}^{{commit}}")


def _plan_sha256(plan_path: Path) -> str:
    """SHA-256 of the plan file bytes, or ``""`` when it cannot be read."""
    try:
        return sha256_text(plan_path.read_bytes().decode("utf-8", errors="replace"))
    except OSError:
        return ""


def _parse_no_duplicates(text: str):
    """Parse *text* as JSON, rejecting duplicate object keys.

    Returns ``(payload, error)`` — ``payload`` is the parsed value or ``None``,
    ``error`` is a message or ``""``.  Duplicate keys are a hand-edit artefact
    and are refused, since a later key silently overriding an earlier one is
    exactly the ambiguity the evidence record must not rest on.
    """
    def _pairs(pairs):
        out: dict = {}
        for key, value in pairs:
            if key in out:
                raise _DuplicateKey(key)
            out[key] = value
        return out

    class _DuplicateKey(Exception):
        pass

    try:
        payload = json.loads(text, object_pairs_hook=_pairs)
    except _DuplicateKey as exc:
        return None, f"duplicate key {str(exc)!r} in plan"
    except (ValueError, UnicodeDecodeError) as exc:
        return None, f"not valid JSON: {exc}"
    return payload, ""


# ── Snapshot validation ────────────────────────────────────────────────────

def _validate_snapshot(payload, plan_path: Path) -> "list[str]":
    """The problems with a parsed plan snapshot, one string each.

    Checks the top-level shape, the task list, the task schema, duplicate task
    ids and path escapes.  ``[]`` means the snapshot is a usable plan.
    """
    problems: list = []
    if not isinstance(payload, dict):
        problems.append("plan is not a JSON object")
        return problems
    tasks = payload.get("tasks", [])
    if not isinstance(tasks, list):
        problems.append("'tasks' is not a list")
        return problems

    seen: set = set()
    for idx, task in enumerate(tasks):
        if not isinstance(task, dict):
            problems.append(f"task #{idx} is not an object")
            continue
        for fname, expected in (("id", str), ("title", str), ("instruction", str),
                                ("acceptance_check", str), ("status", str)):
            value = task.get(fname)
            if not isinstance(value, expected):
                problems.append(
                    f"task #{idx} ({task.get('id', '<no id>')}): field "
                    f"{fname!r} must be {expected.__name__}, got "
                    f"{type(value).__name__}"
                )
        tid = task.get("id")
        if isinstance(tid, str):
            if not tid.strip():
                problems.append(f"task #{idx}: 'id' must be non-empty")
            elif tid in seen:
                problems.append(f"duplicate task id {tid!r}")
            else:
                seen.add(tid)
        targets = task.get("target_files")
        if not isinstance(targets, list):
            problems.append(
                f"task #{idx} ({tid}): 'target_files' must be a list")
        else:
            for rel in targets:
                if not _safe_rel(rel):
                    problems.append(
                        f"task #{idx} ({tid}): target path {rel!r} escapes the repo")
        for loc in task.get("cited_locations") or []:
            if not isinstance(loc, dict):
                problems.append(
                    f"task #{idx} ({tid}): cited location is not an object")
                continue
            rel = loc.get("file", "")
            if rel and not _safe_rel(rel):
                problems.append(
                    f"task #{idx} ({tid}): cited path {rel!r} escapes the repo")
    return problems


def _emission_state(plan_path: Path) -> str:
    """The sibling ``plan.emitted`` marker: ``complete``, ``started`` or ``""``.

    An absent marker reads as ``""`` (no emission has ever been recorded);
    a malformed marker reads as ``"malformed"`` so the caller can refuse it.
    Fail-open: an unreadable marker is ``""``.
    """
    marker = plan_path.parent / "plan.emitted"
    try:
        text = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if text in (_EMISSION_COMPLETE, _EMISSION_STARTED):
        return text
    return "malformed"


# ── Disposable export ──────────────────────────────────────────────────────

def _export_commit(repo: Path, sha: str) -> Path:
    """A fresh temp directory holding the exact tree of *sha*.

    ``git archive`` streams the commit's tree into a ``tar`` and extracts it
    into a temp dir, so the source is read at exactly *sha* without touching
    the working tree, the index or the branch.  Raises ``RuntimeError`` with a
    readable message when the commit cannot be exported.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "archive", "--format=tar", sha],
            capture_output=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"cannot export {sha}: {exc}") from exc
    if proc.returncode:
        raise RuntimeError(
            f"cannot export {sha}: {(proc.stderr or b'').decode('utf-8', 'replace').strip()}")
    tmp = Path(tempfile.mkdtemp(prefix="plan-input-export-"))
    try:
        with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tar:
            tar.extractall(tmp)  # noqa: S202 — the archive is the repo's own tree
    except (tarfile.TarError, OSError) as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(f"cannot extract {sha}: {exc}") from exc
    return tmp


# ── Cited blobs and excerpts ───────────────────────────────────────────────

def _cited_paths(task: dict) -> list:
    """The distinct repo-relative paths the task cites, in order."""
    out: list = []
    for loc in task.get("cited_locations") or []:
        if isinstance(loc, dict):
            rel = loc.get("file", "")
            if rel and rel not in out:
                out.append(rel)
    for rel in task.get("target_files") or []:
        if rel and rel not in out:
            out.append(rel)
    return out


def _blob_id(repo: Path, sha: str, rel: str) -> str:
    """The Git blob SHA of *rel* at *sha*, or ``""`` when absent."""
    return _git_out(repo, "rev-parse", f"{sha}:{rel}")


def _excerpts(task: dict, export: Path, repo: Path, sha: str) -> list:
    """The bounded source excerpts for every cited path, with line numbers.

    A cited line range is honoured; without one a bounded window around the
    first matching line of the cited symbol (or the top of the file) is used,
    cut to ``EXCERPT_BUDGET`` characters.  A file missing from the export is
    recorded with an empty excerpt and no blob id, never silently dropped.
    """
    out: list = []
    locs = {loc.get("file"): loc for loc in (task.get("cited_locations") or [])
            if isinstance(loc, dict)}
    for rel in _cited_paths(task):
        file_path = export / rel
        text = ""
        try:
            text = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        loc = locs.get(rel, {})
        line_start = loc.get("line_start")
        line_end = loc.get("line_end")
        lines = text.splitlines()
        excerpt_lines: list = []
        truncated = False
        if isinstance(line_start, int) and isinstance(line_end, int) and line_end >= line_start:
            start = max(1, line_start)
            end = min(len(lines), line_end)
            excerpt_lines = lines[start - 1:end]
            actual_start = start
        else:
            # No usable range: a bounded window around the symbol's first match.
            symbol = loc.get("symbol") or ""
            start_line = 1
            if symbol:
                for i, line in enumerate(lines, 1):
                    if symbol in line:
                        start_line = max(1, i - EXCERPT_CONTEXT_LINES // 2)
                        break
            end_line = min(len(lines), start_line + EXCERPT_CONTEXT_LINES - 1)
            excerpt_lines = lines[start_line - 1:end_line]
            actual_start = start_line
        body = "\n".join(excerpt_lines)
        if len(body) > EXCERPT_BUDGET:
            body = body[:EXCERPT_BUDGET]
            truncated = True
        out.append(SourceExcerpt(
            path=rel,
            line_start=actual_start,
            line_end=actual_start + len(excerpt_lines) - 1,
            text=body,
            truncated=truncated,
            blob_id=_blob_id(repo, sha, rel),
        ))
    return out


# ── Default Gate 1 verification ────────────────────────────────────────────

def _default_verify(config, config_path: Optional[str], task_mode: str):
    """The real verification callable: Gate 1 over the single candidate.

    Builds one collect bridge against the target (fresh matching facts only),
    runs ``filter_candidates`` on the disposable export of the exact source
    commit, and returns a :class:`Gate1Outcome`.  Fail-open: any exception in
    the gate path is an *inconclusive* outcome, never a raise, so a broken
    provider cannot fail the preflight — it just cannot confirm the defect.
    """
    from tools.auto.collect_bridge import make_collect_bridge
    from tools.auto.gate1_filter import (
        _is_technical_failure, filter_candidates,
    )
    from tools.auto.plan_validator import _presence_check_skip_reason

    def verify(candidate: CandidateTask, base_dir: Path, config_obj) -> Gate1Outcome:
        skip_reason = _presence_check_skip_reason(config_obj, task_mode)
        bridge = None
        collect_status = "absent"
        try:
            bridge = make_collect_bridge(
                base_dir, config_obj, config_path=config_path, task_mode=task_mode)
        except Exception as exc:  # noqa: BLE001 — a broken collect is "no data"
            logger.warning("plan_input: collect bridge failed: %s", exc)
        if bridge is not None:
            try:
                collect_status = str(getattr(bridge, "status", "absent") or "absent")
            except Exception:  # noqa: BLE001
                collect_status = "absent"
        collect_used = bool(getattr(bridge, "usable", False))
        collect_fresh = collect_status == "fresh" and collect_used
        try:
            accepted, rejected = filter_candidates(
                [candidate], base_dir, config_obj,
                cluster_files=None, task_mode=task_mode,
                collect_bridge=bridge,
            )
        except Exception as exc:  # noqa: BLE001 — provider failure is inconclusive
            logger.warning("plan_input: Gate 1 failed for %s: %s", candidate.title, exc)
            return Gate1Outcome(
                accepted=False, stage="presence", reason=f"LLM call failed: {exc}",
                technical=True, presence_skipped=bool(skip_reason),
                presence_skip_reason=skip_reason, collect_used=collect_used,
                collect_fresh=collect_fresh, collect_status=collect_status,
            )
        if not rejected:
            # The single candidate passed: record whether Stage B ran.
            return Gate1Outcome(
                accepted=True, stage="presence", reason="presence check passed",
                technical=False, presence_skipped=bool(skip_reason),
                presence_skip_reason=skip_reason, collect_used=collect_used,
                collect_fresh=collect_fresh, collect_status=collect_status,
            )
        result = rejected[0]
        return Gate1Outcome(
            accepted=False, stage=result.stage, reason=result.reason,
            technical=_is_technical_failure(result.reason),
            presence_skipped=bool(skip_reason), presence_skip_reason=skip_reason,
            collect_used=collect_used, collect_fresh=collect_fresh,
            collect_status=collect_status,
        )

    return verify


# ── Eligibility listing ────────────────────────────────────────────────────

def list_eligible_tasks(
    target,
    plan_path,
    source_commit: str,
    config=None,
    *,
    require_marker: bool = True,
) -> list:
    """The ``todo`` task ids with every dependency ``done`` — zero model calls.

    Read-only.  An incomplete emission (``started``/``malformed`` marker) yields
    ``[]``, as does a malformed plan or a plan whose recorded target differs
    from *target*.  Manual suggestions (which only appear in Markdown, not in
    ``plan.json``) are never returned — only real ``todo`` tasks are.
    """
    target = Path(target).resolve()
    plan_path = Path(plan_path)
    if not plan_path.is_file():
        return []
    try:
        text = plan_path.read_text(encoding="utf-8")
    except OSError:
        return []
    payload, error = _parse_no_duplicates(text)
    if error or not isinstance(payload, dict):
        return []
    if _validate_snapshot(payload, plan_path):
        return []
    if require_marker:
        state = _emission_state(plan_path)
        if state in (_EMISSION_STARTED, "malformed"):
            return []
    recorded = payload.get("base_dir")
    if recorded:
        try:
            if Path(str(recorded)).resolve() != target:
                return []
        except OSError:
            return []
    by_id = {t["id"]: t for t in payload.get("tasks", []) if isinstance(t, dict)}
    eligible: list = []
    for task in payload.get("tasks", []):
        if not isinstance(task, dict) or task.get("status") != "todo":
            continue
        deps = task.get("dependencies") or []
        if all(by_id.get(d, {}).get("status") == "done" for d in deps):
            eligible.append(task["id"])
    return eligible


# ── The preflight ──────────────────────────────────────────────────────────

def prepare_plan_task(
    target,
    source_commit: str,
    plan_path,
    task_id: str,
    config: Optional[configparser.ConfigParser] = None,
    verify: Optional[Callable] = None,
    *,
    config_path: Optional[str] = None,
    allow_unmarked: bool = True,
) -> PlanTaskResult:
    """Prepare exactly one plan task and return its verified evidence record.

    Parameters
    ----------
    target:
        The git repo (root, or the repo passed to ``--target``) the plan lives
        in.  Never modified.
    source_commit:
        The commit whose tree the citations are validated against — normally
        ``HEAD`` of *target*.
    plan_path:
        The ``plan.json`` to read (the caller resolves it under the target).
    task_id:
        Exactly one task id.  Never interpreted as a path, never falls back to
        another task.
    config:
        The host ``agents.ini`` parsed, or ``None`` for built-in defaults.
        Supplies Auto settings (``[auto] task_mode``) and Gate 1 config.  Never
        mutated.
    verify:
        Injectable verification callable ``(candidate, base_dir, config) ->
        Gate1Outcome``.  ``None`` builds the real Gate 1 path (a disposable
        export of *source_commit* plus ``filter_candidates``).
    config_path:
        The path to the host config, for the collect bridge's staleness check.
    allow_unmarked:
        Whether a missing ``plan.emitted`` marker may proceed.  The preflight
        is only ever called with an explicit task id (``plan-check --task`` or
        ``draft --plan-task``), so the default ``True`` matches the rule that
        only an explicit request may run fresh single-task validation.  A
        ``started`` or malformed marker is always refused.

    Returns
    -------
    PlanTaskResult
        ``ok`` with the :class:`PlanTaskEvidence`, or a :class:`Refusal`.
        Never raises for anything to do with the plan, the source or the
        verification — a provider failure is an *inconclusive* outcome.
    """
    target = Path(target).resolve()
    plan_path = Path(plan_path)

    if not target.is_dir():
        return PlanTaskResult(False, refusal=Refusal(
            "invalid_input", f"target {target} is not a directory"))
    if not _is_git_repo(target):
        return PlanTaskResult(False, refusal=Refusal(
            "invalid_input", f"target {target} is not a git repository"))

    sha = _resolve_commit(target, source_commit)
    if not sha:
        return PlanTaskResult(False, refusal=Refusal(
            "invalid_input",
            f"source commit {source_commit!r} does not resolve in {target}"))

    common_dir = _git_out(target, "rev-parse", "--git-common-dir")
    canonical_target = _git_out(target, "rev-parse", "--show-toplevel") or str(target)
    canonical_target = str(Path(canonical_target).resolve())

    if not plan_path.is_file():
        return PlanTaskResult(False, refusal=Refusal(
            "no_plan",
            f"no Auto plan at {plan_path} — task import is unavailable; generate "
            f"a plan with the operator's goal, then list eligible ids"))

    try:
        plan_text = plan_path.read_text(encoding="utf-8")
    except OSError as exc:
        return PlanTaskResult(False, refusal=Refusal(
            "malformed_plan", f"cannot read {plan_path}: {exc}"))

    payload, error = _parse_no_duplicates(plan_text)
    if error:
        return PlanTaskResult(False, refusal=Refusal(
            "malformed_plan", f"{plan_path} is {error}"))
    if not isinstance(payload, dict):
        return PlanTaskResult(False, refusal=Refusal(
            "malformed_plan", f"{plan_path} is not a JSON object"))

    snapshot_problems = _validate_snapshot(payload, plan_path)
    if snapshot_problems:
        return PlanTaskResult(False, refusal=Refusal(
            "malformed_plan", f"{plan_path}: {snapshot_problems[0]}"))

    # The recorded target must be this repo — a plan built for another repo is
    # never silently read as evidence about this one.
    recorded = payload.get("base_dir")
    if recorded:
        try:
            recorded_target = str(Path(str(recorded)).resolve())
        except OSError:
            recorded_target = str(recorded)
        if recorded_target != canonical_target:
            return PlanTaskResult(False, refusal=Refusal(
                "wrong_target",
                f"{plan_path} records base_dir {recorded_target!r}, not this "
                f"target {canonical_target!r} — the plan belongs to another repo"))

    tasks = payload.get("tasks", [])
    by_id = {t["id"]: t for t in tasks if isinstance(t, dict)}
    task = by_id.get(task_id)
    if task is None:
        return PlanTaskResult(False, refusal=Refusal(
            "task_not_eligible",
            f"task {task_id!r} is not in {plan_path} — it cannot be imported"))
    if not isinstance(task_id, str) or not task_id.strip():
        return PlanTaskResult(False, refusal=Refusal(
            "invalid_input", "task id must be a non-empty string"))

    status = task.get("status")
    if status == "done":
        return PlanTaskResult(False, refusal=Refusal(
            "task_not_eligible",
            f"task {task_id!r} is already done — nothing to verify"))
    if status == "blocked":
        return PlanTaskResult(False, refusal=Refusal(
            "task_not_eligible",
            f"task {task_id!r} is blocked — it is not eligible"))
    if status == "in_progress":
        return PlanTaskResult(False, refusal=Refusal(
            "task_not_eligible",
            f"task {task_id!r} is actively executing — refuse to import it mid-run"))

    # Dependencies must all be present and done.
    missing_deps = []
    pending_deps = []
    for dep in task.get("dependencies") or []:
        dep_task = by_id.get(dep)
        if dep_task is None:
            missing_deps.append(dep)
        elif dep_task.get("status") != "done":
            pending_deps.append(dep)
    if missing_deps:
        return PlanTaskResult(False, refusal=Refusal(
            "task_not_eligible",
            f"task {task_id!r} depends on missing task(s) {', '.join(missing_deps)}"))
    if pending_deps:
        return PlanTaskResult(False, refusal=Refusal(
            "task_not_eligible",
            f"task {task_id!r} depends on unfinished task(s) "
            f"{', '.join(pending_deps)} — only a task whose dependencies are "
            f"done is eligible"))

    # The emission marker: started or malformed always refuse; absent proceeds
    # only when the explicit-task rule says so.
    emission = _emission_state(plan_path)
    if emission == _EMISSION_STARTED:
        return PlanTaskResult(False, refusal=Refusal(
            "partial_emission",
            f"{plan_path.parent / 'plan.emitted'} says 'started' — the plan "
            f"emission did not finish; check for a {plan_path}.bak snapshot or "
            f"re-generate the plan"))
    if emission == "malformed":
        return PlanTaskResult(False, refusal=Refusal(
            "partial_emission",
            f"{plan_path.parent / 'plan.emitted'} is malformed — inspect it and "
            f"restore a valid marker or re-generate the plan"))
    if not emission and not allow_unmarked:
        return PlanTaskResult(False, refusal=Refusal(
            "no_marker",
            f"no {plan_path.parent / 'plan.emitted'} marker — only an explicit "
            f"plan-check --task may proceed without one"))

    # Disposable export of the exact source commit; never the working tree.
    export = None
    try:
        export = _export_commit(target, sha)
    except RuntimeError as exc:
        return PlanTaskResult(False, refusal=Refusal(
            "invalid_input", str(exc)))

    # The snapshot must not change while we validate it — including during the
    # export.  A plan rewritten mid-validation is refused, never silently used.
    try:
        plan_text_after = plan_path.read_text(encoding="utf-8")
    except OSError:
        plan_text_after = plan_text
    if plan_text_after != plan_text:
        return PlanTaskResult(False, refusal=Refusal(
            "snapshot_changed",
            f"{plan_path} changed while it was being validated — re-run"))

    try:
        task_mode = "code"
        if config is not None:
            raw_mode = config.get("auto", "task_mode", fallback="code")
            from tools.auto.utils import normalize_task_mode
            task_mode, _warning = normalize_task_mode(raw_mode)

        candidate = _task_to_candidate(task)
        if verify is None:
            verify = _default_verify(config, config_path, task_mode)
        outcome = verify(candidate, export, config or configparser.ConfigParser())
    except Exception as exc:  # noqa: BLE001 — a broken verifier is inconclusive
        logger.warning("plan_input: verification failed for %s: %s", task_id, exc)
        outcome = Gate1Outcome(
            accepted=False, stage="presence", reason=f"verification failed: {exc}",
            technical=True,
        )

    # Gate 1 outcome → a distinct disposition.
    new_file = bool(getattr(candidate.cited_location, "new_file", False))
    if outcome.technical:
        disposition = "inconclusive"
    elif not outcome.accepted:
        disposition = "rejected"
    elif new_file:
        disposition = "confirmed"
    elif outcome.presence_skipped:
        disposition = "skipped"
    else:
        disposition = "confirmed"

    exemption_note = ""
    if new_file and disposition == "confirmed":
        exemption_note = (
            "new-file request with no existing defect to confirm — proceeded "
            "with explicit structural evidence (the cited file does not exist "
            "at the source commit yet); presence was not checked"
        )

    dependency_snapshot = {d: by_id.get(d, {}).get("status", "missing")
                           for d in (task.get("dependencies") or [])}
    excerpts = _excerpts(task, export, target, sha)
    blob_ids = tuple(e.blob_id for e in excerpts if e.blob_id)
    cited_locations = tuple(task.get("cited_locations") or [])

    evidence = PlanTaskEvidence(
        canonical_target=canonical_target,
        common_dir=common_dir,
        source_sha=sha,
        plan_sha256=_plan_sha256(plan_path),
        plan_path=str(plan_path),
        task_id=task_id,
        task_digest=sha256_text(canonical_json(task)),
        goal=str(payload.get("goal", "")),
        title=str(task.get("title", "")),
        instruction=str(task.get("instruction", "")),
        target_files=tuple(str(f) for f in (task.get("target_files") or [])),
        cited_locations=cited_locations,
        dependencies=tuple(str(d) for d in (task.get("dependencies") or [])),
        dependency_snapshot=dependency_snapshot,
        acceptance_check=str(task.get("acceptance_check", "")),
        gate1_outcome=disposition,
        gate1_stage=outcome.stage,
        gate1_reason=outcome.reason,
        presence_skipped=outcome.presence_skipped,
        presence_skip_reason=outcome.presence_skip_reason,
        collect_used=outcome.collect_used,
        collect_fresh=outcome.collect_fresh,
        collect_status=outcome.collect_status,
        blob_ids=blob_ids,
        excerpts=tuple(excerpts),
        new_file_exemption=new_file and disposition == "confirmed",
        exemption_note=exemption_note,
    )
    # `ok` means "this task is verified and eligible".  A rejected, inconclusive
    # or presence-skipped task still returns its evidence record (it is the
    # diagnostics a reviewer needs) but is not importable.
    return PlanTaskResult(disposition == "confirmed", evidence=evidence)


def _task_to_candidate(task: dict) -> CandidateTask:
    """Reconstruct the :class:`CandidateTask` Gate 1 expects from a plan task.

    Delegates to ``plan_validator._task_to_candidate`` so the two never drift
    apart — the conversion is the same one ``--validate-plan`` trusts.
    """
    from tools.auto.plan_validator import _task_to_candidate as _convert
    return _convert(task)
