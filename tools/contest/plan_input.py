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
artifacts and the backlog are all read-only. The source is checked through a
disposable export built from verified Git objects at the exact source commit,
so checkout filters, export attributes, replace refs and the target's working
tree cannot change the evidence.

The saved plan alone cannot establish the historical source SHA or prove an
earlier model verdict, so the evidence record records the source SHA, the plan
digest and the *current* Gate 1 outcome — not a claim about what a previous run
believed.
"""

from __future__ import annotations

import configparser
import hashlib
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
    return _git_out(repo, "--no-replace-objects", "rev-parse", "--verify",
                    f"{source_commit}^{{commit}}")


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

def _validate_line_range(loc: dict, where: str) -> list:
    """Problems with one cited location's ``line_start``/``line_end`` fields."""
    problems: list = []
    bounds = {}
    for key in ("line_start", "line_end"):
        if key not in loc or loc[key] is None:
            continue
        value = loc[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            problems.append(f"{where}: {key} {value!r} is not a positive integer")
            continue
        bounds[key] = value
    if "line_start" in bounds and "line_end" in bounds \
            and bounds["line_end"] < bounds["line_start"]:
        problems.append(
            f"{where}: line_end {bounds['line_end']} is before line_start "
            f"{bounds['line_start']}")
    return problems


def _dependency_cycle(graph: dict) -> list:
    """One dependency cycle in *graph* as a node list, or ``[]`` when acyclic."""
    state: dict = {}
    stack: list = []

    def visit(node):
        state[node] = 1
        stack.append(node)
        for dep in graph.get(node, []):
            if dep not in graph:
                continue
            if state.get(dep) == 1:
                start = stack.index(dep)
                return stack[start:] + [dep]
            if state.get(dep) is None:
                found = visit(dep)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return []

    for node in graph:
        if state.get(node) is None:
            found = visit(node)
            if found:
                return found
    return []


def _validate_snapshot(payload, plan_path: Path) -> "list[str]":
    """The problems with a parsed plan snapshot, one string each.

    Checks the top-level shape, the task list, the task schema, duplicate task
    ids, path escapes, citation line ranges and dependency shape (list of
    non-empty unique string ids, no self-dependency, no cycle).  Unknown and
    unfinished dependency ids stay a selection/listing concern so a selected
    task keeps its actionable refusal.  ``[]`` means the snapshot is usable.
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
    known_ids: set = set()
    by_id: dict = {}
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
                known_ids.add(tid)
                by_id[tid] = task

    graph: dict = {}
    for idx, task in enumerate(tasks):
        if not isinstance(task, dict):
            continue
        tid = task.get("id")
        targets = task.get("target_files")
        if not isinstance(targets, list):
            problems.append(
                f"task #{idx} ({tid}): 'target_files' must be a list")
        else:
            for rel in targets:
                if not _safe_rel(rel):
                    problems.append(
                        f"task #{idx} ({tid}): target path {rel!r} escapes the repo")
        cited = task.get("cited_locations")
        if cited is not None and not isinstance(cited, list):
            problems.append(
                f"task #{idx} ({tid}): 'cited_locations' must be a list")
            cited = []
        for loc in cited or []:
            if not isinstance(loc, dict):
                problems.append(
                    f"task #{idx} ({tid}): cited location is not an object")
                continue
            symbol = loc.get("symbol")
            if symbol is not None and not isinstance(symbol, str):
                problems.append(
                    f"task #{idx} ({tid}): cited symbol must be a string")
            rel = loc.get("file", "")
            if rel is not None and not isinstance(rel, str):
                problems.append(
                    f"task #{idx} ({tid}): cited path {rel!r} is not a string")
            elif rel and not _safe_rel(rel):
                problems.append(
                    f"task #{idx} ({tid}): cited path {rel!r} escapes the repo")
            problems.extend(_validate_line_range(
                loc, f"task #{idx} ({tid}) cited location {rel!r}"))
        deps = task.get("dependencies")
        if deps is None:
            deps = []
        if not isinstance(deps, list):
            problems.append(
                f"task #{idx} ({tid}): 'dependencies' must be a list")
            continue
        seen_deps: set = set()
        edges: list = []
        for dep in deps:
            if not isinstance(dep, str) or not dep.strip():
                problems.append(
                    f"task #{idx} ({tid}): dependency {dep!r} is not a "
                    f"non-empty string")
                continue
            if dep in seen_deps:
                problems.append(
                    f"task #{idx} ({tid}): duplicate dependency {dep!r}")
                continue
            seen_deps.add(dep)
            if isinstance(tid, str) and dep == tid:
                problems.append(
                    f"task #{idx} ({tid}): task depends on itself")
                continue
            edges.append(dep)
        if isinstance(tid, str) and tid in known_ids:
            graph[tid] = edges
    cycle = _dependency_cycle(graph)
    if cycle:
        problems.append("dependency cycle: " + " -> ".join(cycle))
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
    except (OSError, UnicodeDecodeError):
        return ""
    if text in (_EMISSION_COMPLETE, _EMISSION_STARTED):
        return text
    return "malformed"


# ── Disposable export ──────────────────────────────────────────────────────

#: Prefix of every temp dir :func:`_export_commit` creates.  Cleanup removes
#: only a directory carrying it (under the system temp dir), so a caller-owned
#: input is never deleted.
_EXPORT_PREFIX = "plan-input-export-"


def _owned_export(path) -> bool:
    """Whether *path* is a temp dir this module created for an export."""
    try:
        candidate = Path(path).resolve()
        return (candidate.name.startswith(_EXPORT_PREFIX)
                and candidate.parent == Path(tempfile.gettempdir()).resolve())
    except OSError:
        return False


def _export_commit(repo: Path, sha: str) -> Path:
    """A fresh temp directory holding the exact tree of *sha*.

    Read and hash-check the commit's stored Git objects directly. This ignores
    replace refs, checkout filters, and ``export-ignore``/``export-subst``
    attributes. Only regular files and directories are materialized; links and
    special entries are excluded before the verifier can read them. Raises
    ``RuntimeError`` with a readable message when the commit cannot be exported.
    """
    from tools.contest import interface_check as interface

    tmp = Path(tempfile.mkdtemp(prefix=_EXPORT_PREFIX))
    try:
        # interface_check's object reader verifies each object id and disables
        # replacements and lazy fetches. Its archive writer is reused here so
        # verification sees the exact committed files, including export-ignored
        # files. Filter links before extraction: citation evidence is read only
        # from regular blobs below, and the verifier never follows links either.
        with tempfile.TemporaryFile() as stream:
            with interface._ObjectReader(repo) as reader, tarfile.open(
                    fileobj=stream, mode="w") as archive:
                interface._write_tar(reader, sha, archive)
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                archive.members = [member for member in archive.getmembers()
                                   if member.isdir() or member.isreg()]
                interface._safe_extract(archive, tmp)
    except (interface.PackError, OSError, tarfile.TarError, ValueError) as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(f"cannot export {sha}: {exc}") from exc
    return tmp


# ── Cited blobs and excerpts ───────────────────────────────────────────────

def _cited_paths(task: dict) -> list:
    """The distinct repo-relative paths the task cites, in order."""
    out: list = []
    cited = task.get("cited_locations")
    for loc in cited if isinstance(cited, list) else []:
        if isinstance(loc, dict):
            rel = loc.get("file", "")
            if isinstance(rel, str) and rel and rel not in out:
                out.append(rel)
    targets = task.get("target_files")
    for rel in targets if isinstance(targets, list) else []:
        if isinstance(rel, str) and rel and rel not in out:
            out.append(rel)
    return out


def _git_bytes(repo: Path, *args: str) -> tuple[int, bytes]:
    """``git <args>`` raw stdout bytes — never raises."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return 1, b""
    return proc.returncode, proc.stdout or b""


def _regular_blob(repo: Path, sha: str, rel: str) -> str:
    """The blob id of *rel* at *sha* when it is a regular file, else ``""``.

    Uses ``ls-tree`` so a symlink (mode ``120000``), a gitlink or a path under
    a symlinked ancestor is never mistaken for a regular file.
    """
    if not _safe_rel(rel):
        return ""
    code, out, _err = _git(repo, "--no-replace-objects", "ls-tree", "-z",
                           sha, "--", ":(literal)" + rel)
    if code != 0:
        return ""
    for entry in out.split("\0"):
        if not entry:
            continue
        meta, tab, path = entry.partition("\t")
        if not tab:
            continue
        fields = meta.split()
        if len(fields) != 3 or path != rel:
            continue
        mode, kind, oid = fields
        if kind == "blob" and mode in ("100644", "100755"):
            return oid
    return ""


def _blob_text(repo: Path, sha: str, rel: str) -> tuple[str, str]:
    """``(blob_id, text)`` of *rel*'s regular blob at *sha*, or ``("", "")``.

    Reads the exact bytes of the pinned blob object, never the working tree or
    a link referent, so the excerpt and its recorded Git object are the same
    bytes.
    """
    oid = _regular_blob(repo, sha, rel)
    if not oid:
        return "", ""
    code, data = _git_bytes(repo, "--no-replace-objects", "cat-file", "blob", oid)
    if code != 0:
        return "", ""
    return oid, data.decode("utf-8", errors="replace")


def _blob_id(repo: Path, sha: str, rel: str) -> str:
    """The Git blob SHA of regular *rel* at *sha*, or ``""`` when absent."""
    return _regular_blob(repo, sha, rel)


def _excerpts(task: dict, export: Path, repo: Path, sha: str) -> list:
    """The bounded source excerpts for every cited path, with line numbers.

    Evidence is read only from the regular blob at the pinned commit, so a
    symlink's referent is never read and the recorded blob id is the object the
    bytes came from.  A cited line range is honoured only when it overlaps the
    file; an invalid, empty or out-of-range range yields an explicit absence
    (``line_start == line_end == 0``) rather than a reversed range.  Without a
    range a bounded window around the cited symbol (or the top) is used, cut to
    ``EXCERPT_BUDGET`` characters.  A missing file is recorded with an empty
    excerpt and no blob id, never silently dropped.
    """
    out: list = []
    cited = task.get("cited_locations")
    locations: dict[str, list[dict]] = {}
    for location in cited if isinstance(cited, list) else []:
        if isinstance(location, dict) and isinstance(location.get("file"), str):
            locations.setdefault(location["file"], []).append(location)
    for rel in _cited_paths(task):
        oid, text = _blob_text(repo, sha, rel)
        for loc in locations.get(rel) or [{}]:
            line_start = loc.get("line_start")
            line_end = loc.get("line_end")
            lines = text.splitlines()
            excerpt_lines: list = []
            truncated = False
            actual_start = 0
            actual_end = 0
            valid_range = (
                isinstance(line_start, int) and not isinstance(line_start, bool)
                and isinstance(line_end, int) and not isinstance(line_end, bool)
                and line_start >= 1 and line_end >= line_start
            )
            if valid_range:
                if lines and line_start <= len(lines):
                    start = max(1, line_start)
                    end = min(len(lines), line_end)
                    if start <= end:
                        excerpt_lines = lines[start - 1:end]
                        actual_start, actual_end = start, end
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
                if lines and start_line <= end_line:
                    excerpt_lines = lines[start_line - 1:end_line]
                    actual_start, actual_end = start_line, end_line
            body = "\n".join(excerpt_lines)
            if len(body) > EXCERPT_BUDGET:
                body = body[:EXCERPT_BUDGET]
                truncated = True
                if excerpt_lines:
                    actual_end = actual_start + body.count("\n")
            out.append(SourceExcerpt(
                path=rel,
                line_start=actual_start,
                line_end=actual_end,
                text=body,
                truncated=truncated,
                blob_id=oid,
            ))
    return out


# ── Default Gate 1 verification ────────────────────────────────────────────


def _copy_collect(target: Path, export: Path, config, sha: str) -> None:
    """Copy only a fresh, base-pinned collect artifact into the disposable export."""
    try:
        from tools.collect.cli import resolve_collect_dir

        source = resolve_collect_dir(target, config)
        destination = resolve_collect_dir(export, config)
        destination.resolve().relative_to(Path(export).resolve())
        if source.is_symlink() or destination.exists() or destination.is_symlink():
            return
        artifact = source / "artifact.json"
        manifest_path = source / "collect_manifest.json"
        if any(path.is_symlink() or not path.is_file() for path in
               (artifact, manifest_path)):
            return
        manifest = json.loads(manifest_path.read_bytes())
        if (not isinstance(manifest, dict) or manifest.get("git_sha") != sha
                or manifest.get("dirty") is not False):
            return
        destination.mkdir(parents=True)
        shutil.copyfile(artifact, destination / artifact.name)
        shutil.copyfile(manifest_path, destination / manifest_path.name)
    except Exception as exc:  # noqa: BLE001 — missing or stale facts are no facts
        logger.warning("plan_input: fresh collect data not copied: %s", exc)


def _default_verify(config, config_path: Optional[str], task_mode: str,
                    target: Optional[Path] = None, sha: str = ""):
    """The real verification callable: Gate 1 over the single candidate.

    Builds one collect bridge against the target (fresh matching facts only),
    runs ``filter_candidates`` on the disposable export of the exact source
    commit, and returns a :class:`Gate1Outcome`.  Fail-open: any exception in
    the gate path is an *inconclusive* outcome, never a raise, so a broken
    provider cannot fail the preflight — it just cannot confirm the defect.
    """
    from tools.auto.collect_bridge import make_collect_bridge
    from tools.auto.gate1_filter import (
        UNKNOWN_PRESENCE_REASON, _is_technical_failure, filter_candidates,
    )
    from tools.auto.plan_validator import _presence_check_skip_reason

    def verify(candidate: CandidateTask, base_dir: Path, config_obj) -> Gate1Outcome:
        skip_reason = _presence_check_skip_reason(config_obj, task_mode)
        if target is not None:
            _copy_collect(target, base_dir, config_obj, sha)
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
        counters: dict = {}
        try:
            accepted, rejected = filter_candidates(
                [candidate], base_dir, config_obj,
                cluster_files=None, task_mode=task_mode,
                collect_bridge=bridge, counters=counters,
            )
        except Exception as exc:  # noqa: BLE001 — provider failure is inconclusive
            logger.warning("plan_input: Gate 1 failed for %s: %s", candidate.title, exc)
            return Gate1Outcome(
                accepted=False, stage="presence", reason=f"LLM call failed: {exc}",
                technical=True, presence_skipped=bool(skip_reason),
                presence_skip_reason=skip_reason, collect_used=collect_used,
                collect_fresh=collect_fresh, collect_status=collect_status,
            )
        if not rejected and (not accepted or counters.get("presence_unknown")):
            return Gate1Outcome(
                accepted=False, stage="presence",
                reason="presence check gave no verdict", technical=True,
                presence_skipped=bool(skip_reason),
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
            technical=(_is_technical_failure(result.reason)
                       or result.reason.startswith(UNKNOWN_PRESENCE_REASON)),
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
    except (OSError, UnicodeDecodeError):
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
    by_id = {t["id"]: t for t in payload.get("tasks", [])
             if isinstance(t, dict) and isinstance(t.get("id"), str)}
    eligible: list = []
    for task in payload.get("tasks", []):
        if not isinstance(task, dict) or task.get("status") != "todo":
            continue
        if _dependencies_done(by_id, task.get("dependencies")):
            eligible.append(task["id"])
    return eligible


def _dependencies_done(by_id: dict, deps) -> bool:
    """Whether every dependency in *deps* names a known ``done`` task.

    Shared by listing and selection so both agree; malformed entries and
    unhashable objects are simply not eligible, never a ``TypeError``.
    """
    if deps is None:
        return True
    if not isinstance(deps, list):
        return False
    for dep in deps:
        if not isinstance(dep, str) or not dep.strip():
            return False
        dep_task = by_id.get(dep)
        if not isinstance(dep_task, dict) or dep_task.get("status") != "done":
            return False
    return True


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
        plan_bytes = plan_path.read_bytes()
        plan_text = plan_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return PlanTaskResult(False, refusal=Refusal(
            "malformed_plan", f"cannot read {plan_path}: {exc}"))
    plan_digest = hashlib.sha256(plan_bytes).hexdigest()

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

    if not isinstance(task_id, str) or not task_id.strip():
        return PlanTaskResult(False, refusal=Refusal(
            "invalid_input", "task id must be a non-empty string"))
    tasks = payload.get("tasks", [])
    by_id = {t["id"]: t for t in tasks
             if isinstance(t, dict) and isinstance(t.get("id"), str)}
    task = by_id.get(task_id)
    if task is None:
        return PlanTaskResult(False, refusal=Refusal(
            "task_not_eligible",
            f"task {task_id!r} is not in {plan_path} — it cannot be imported"))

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
    raw_deps = task.get("dependencies")
    for dep in raw_deps if isinstance(raw_deps, list) else []:
        if not isinstance(dep, str) or not dep.strip():
            return PlanTaskResult(False, refusal=Refusal(
                "malformed_plan", f"task {task_id!r} has a malformed dependency"))
        dep_task = by_id.get(dep)
        if not isinstance(dep_task, dict):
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
        try:
            export = _export_commit(target, sha)
        except RuntimeError as exc:
            return PlanTaskResult(False, refusal=Refusal(
                "invalid_input", str(exc)))

        # The snapshot must not change while we validate it — including during
        # the export.  A plan rewritten mid-validation is refused, never used.
        try:
            plan_bytes_after = plan_path.read_bytes()
        except OSError:
            plan_bytes_after = None
        if plan_bytes_after != plan_bytes:
            return PlanTaskResult(False, refusal=Refusal(
                "snapshot_changed",
                f"{plan_path} changed while it was being validated — re-run"))

        task_mode = "code"
        if config is not None:
            raw_mode = config.get("auto", "task_mode", fallback="code")
            from tools.auto.utils import normalize_task_mode
            task_mode, _warning = normalize_task_mode(raw_mode)

        # A conversion failure is a structured refusal, never a raise or an
        # evidence record built from an unassigned candidate.
        try:
            candidate = _task_to_candidate(task)
        except Exception as exc:  # noqa: BLE001 — malformed task object
            logger.warning("plan_input: cannot convert %s: %s", task_id, exc)
            return PlanTaskResult(False, refusal=Refusal(
                "malformed_plan",
                f"task {task_id!r} cannot be converted for verification: {exc}"))

        try:
            verify_fn = (verify if verify is not None
                         else _default_verify(config, config_path, task_mode,
                                              target=target, sha=sha))
            outcome = verify_fn(candidate, export,
                                config or configparser.ConfigParser())
        except Exception as exc:  # noqa: BLE001 — a broken verifier is inconclusive
            logger.warning("plan_input: verification failed for %s: %s", task_id, exc)
            outcome = Gate1Outcome(
                accepted=False, stage="presence", reason=f"verification failed: {exc}",
                technical=True,
            )

        # A plan can be edited while Gate 1 is running. Never stamp those new
        # bytes with the verdict for the old task snapshot.
        try:
            plan_bytes_after_verify = plan_path.read_bytes()
        except OSError:
            plan_bytes_after_verify = None
        if plan_bytes_after_verify != plan_bytes:
            return PlanTaskResult(False, refusal=Refusal(
                "snapshot_changed",
                f"{plan_path} changed while it was being validated — re-run"))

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

        deps_list = raw_deps if isinstance(raw_deps, list) else []
        dependency_snapshot = {}
        for dep in deps_list:
            if isinstance(dep, str):
                dep_task = by_id.get(dep)
                dependency_snapshot[dep] = (
                    dep_task.get("status", "missing")
                    if isinstance(dep_task, dict) else "missing")
        excerpts = _excerpts(task, export, target, sha)
        blob_ids = tuple(dict.fromkeys(e.blob_id for e in excerpts if e.blob_id))
        cited_locations = tuple(task.get("cited_locations") or [])

        evidence = PlanTaskEvidence(
            canonical_target=canonical_target,
            common_dir=common_dir,
            source_sha=sha,
            plan_sha256=plan_digest,
            plan_path=str(plan_path),
            task_id=task_id,
            task_digest=sha256_text(canonical_json(task)),
            goal=str(payload.get("goal", "")),
            title=str(task.get("title", "")),
            instruction=str(task.get("instruction", "")),
            target_files=tuple(str(f) for f in (task.get("target_files") or [])),
            cited_locations=cited_locations,
            dependencies=tuple(str(d) for d in deps_list),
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
        # `ok` means "this task is verified and eligible".  A rejected,
        # inconclusive or presence-skipped task still returns its evidence
        # record (the diagnostics a reviewer needs) but is not importable.
        return PlanTaskResult(disposition == "confirmed", evidence=evidence)
    finally:
        if export is not None and _owned_export(export):
            shutil.rmtree(export, ignore_errors=True)


def _task_to_candidate(task: dict) -> CandidateTask:
    """Reconstruct the :class:`CandidateTask` Gate 1 expects from a plan task.

    Delegates to ``plan_validator._task_to_candidate`` so the two never drift
    apart — the conversion is the same one ``--validate-plan`` trusts.
    """
    from tools.auto.plan_validator import _task_to_candidate as _convert
    return _convert(task)
