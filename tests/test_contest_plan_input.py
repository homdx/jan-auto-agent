"""tests/test_contest_plan_input.py — WORKFLOW-2B: one Auto plan task prepared for review.

`tools.contest.plan_input.prepare_plan_task` reads a target's `.agent/plan.json`
(read-only), validates its snapshot and emission marker, selects exactly one
`todo` task with all dependencies done, runs the Gate 1 conversion and the
injected verification against a disposable export of the exact source commit,
and returns a versioned, JSON-serialisable evidence record or a named refusal.
These tests build a tiny git repo in `tmp_path`, seed a plan through
`PrioritisedBacklog.to_state_tasks`, and inject a fake verifier — no model, no
provider, no Kilo session, and the target tree is never modified.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import pytest

from tools.auto.architect import CandidateTask, CitedLocation
from tools.auto.backlog_prioritiser import PrioritisedBacklog, ReadyTask
from tools.contest import cli as contest_cli
from tools.contest import plan_input
from tools.contest.plan_input import Gate1Outcome, PlanTaskEvidence


# ── Fixture helpers ───────────────────────────────────────────────────────────

def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                          check=True, text=True).stdout.strip()


def _candidate(title, instruction, target_files, *, symbol=None,
               line_start=None, line_end=None, new_file=False,
               acceptance="python3 -m pytest -q") -> CandidateTask:
    return CandidateTask(
        title=title,
        instruction=instruction,
        target_files=list(target_files),
        acceptance_check=acceptance,
        cited_location=CitedLocation(
            file=target_files[0], symbol=symbol, line_start=line_start,
            line_end=line_end, new_file=new_file),
        cluster="c1",
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A tiny git repo with a package and an empty `.agent/`."""
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / ".agent").mkdir(parents=True)
    (root / "epic-tasks").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "a.py").write_text("def a():\n    return 1\n")
    (root / ".gitignore").write_text(".agent/\n.collect/\n")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial")
    return root


def _ready(task_id: str, candidate: CandidateTask,
           deps: "list[str] | None" = None) -> ReadyTask:
    return ReadyTask(task_id=task_id, candidate=candidate,
                     dependencies=list(deps or []))


def _write_plan(repo: Path, ready: "list[ReadyTask]", *, goal="test goal",
                base_dir=None, marker="complete", statuses=None,
                extra_top=None, tasks_override=None) -> Path:
    """Seed `.agent/plan.json` from `to_state_tasks`, with the marker."""
    backlog = PrioritisedBacklog(auto_tasks=list(ready), manual_suggestions=[])
    state_tasks = backlog.to_state_tasks()
    statuses = statuses or {}
    for task in state_tasks:
        if task["id"] in statuses:
            task["status"] = statuses[task["id"]]
    if tasks_override is not None:
        state_tasks = tasks_override
    payload = {
        "goal": goal,
        "base_dir": str(base_dir or repo.resolve()),
        "created_at": "t0",
        "tasks": state_tasks,
    }
    if extra_top:
        payload.update(extra_top)
    plan = repo / ".agent" / "plan.json"
    plan.write_text(json.dumps(payload))
    marker_path = repo / ".agent" / "plan.emitted"
    if marker is not None:
        marker_path.write_text(marker + "\n")
    return plan


def _verify_ok(calls) -> Gate1Outcome:
    """A verifier that confirms the task; records the candidate it saw."""
    def verify(candidate, base_dir, config) -> Gate1Outcome:
        calls.append(candidate)
        return Gate1Outcome(
            accepted=True, stage="presence", reason="presence check passed",
            technical=False, presence_skipped=False, collect_used=False,
            collect_fresh=False, collect_status="absent")
    return verify


def _prepared(repo: Path, ready, task_id="AUTO-T1", *, marker="complete",
              verify=None, base_dir=None, statuses=None, extra_top=None,
              allow_unmarked=True):
    calls: list = []
    if verify is None:
        verify = _verify_ok(calls)
    plan = _write_plan(repo, ready, marker=marker, base_dir=base_dir,
                       statuses=statuses, extra_top=extra_top)
    result = plan_input.prepare_plan_task(
        repo, "HEAD", plan, task_id, verify=verify, allow_unmarked=allow_unmarked)
    return result, calls, plan


def _assert_confirmed(result) -> PlanTaskEvidence:
    assert result.ok
    evidence = result.evidence
    assert evidence.gate1_outcome == "confirmed"
    return evidence


# ── Round-trip from PrioritisedBacklog ────────────────────────────────────────

def test_round_trip_to_state_tasks_survives(repo):
    """A task from `PrioritisedBacklog.to_state_tasks` round-trips: the id and
    the acceptance check survive, exactly one task is verified, and a manual
    suggestion (Markdown only) can never be selected."""
    candidate = _candidate("Fix a", "Make a() return 2.", ["pkg/a.py"],
                           symbol="a", line_start=1, line_end=1)
    result, calls, _plan = _prepared(repo, [_ready("AUTO-T1", candidate)])

    evidence = _assert_confirmed(result)
    assert evidence.task_id == "AUTO-T1"
    assert evidence.acceptance_check == candidate.acceptance_check
    assert evidence.title == "Fix a"
    assert evidence.instruction == "Make a() return 2."
    assert evidence.target_files == ("pkg/a.py",)
    assert len(calls) == 1
    assert calls[0].cited_location.symbol == "a"
    # The evidence record is JSON-serialisable and carries a stable digest.
    payload = evidence.to_dict()
    assert isinstance(payload, dict)
    assert payload["task_id"] == "AUTO-T1"
    assert json.dumps(payload)  # serialisable
    assert evidence.digest == plan_input.sha256_text(
        json.dumps(evidence.to_dict(), sort_keys=True, separators=(",", ":")))


def test_manual_suggestion_not_selectable(repo):
    """A manual suggestion lives only in Markdown, not in plan.json tasks — so
    selecting an id the plan does not hold is refused, never inferred."""
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", _candidate(
        "Fix a", "Do it.", ["pkg/a.py"]))], task_id="MANUAL-1")

    assert not result.ok
    assert result.refusal.kind == "task_not_eligible"


# ── Snapshot validation refusals ─────────────────────────────────────────────

def test_missing_task_refused(repo):
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", _candidate(
        "Fix a", "Do it.", ["pkg/a.py"]))], task_id="AUTO-T9")
    assert not result.ok
    assert result.refusal.kind == "task_not_eligible"
    assert "AUTO-T9" in result.refusal.reason


def test_duplicate_task_id_refused(repo):
    task = {"id": "AUTO-T1", "title": "t", "instruction": "i",
            "target_files": ["pkg/a.py"], "acceptance_check": "true",
            "status": "todo", "round": 0, "attempt": 0, "impl_version": 1,
            "cited_locations": [{"file": "pkg/a.py"}], "dependencies": []}
    plan = _write_plan(repo, [], tasks_override=[task, task])
    result = plan_input.prepare_plan_task(repo, "HEAD", plan, "AUTO-T1",
                                          verify=_verify_ok([]))
    assert not result.ok
    assert result.refusal.kind == "malformed_plan"


def test_malformed_task_field_refused(repo):
    task = {"id": "AUTO-T1", "title": "t", "instruction": "i",
            "target_files": "pkg/a.py", "acceptance_check": "true",
            "status": "todo", "round": 0, "attempt": 0, "impl_version": 1,
            "cited_locations": [], "dependencies": []}
    plan = _write_plan(repo, [], tasks_override=[task])
    result = plan_input.prepare_plan_task(repo, "HEAD", plan, "AUTO-T1",
                                          verify=_verify_ok([]))
    assert not result.ok
    assert result.refusal.kind == "malformed_plan"


def test_path_escape_refused(repo):
    task = {"id": "AUTO-T1", "title": "t", "instruction": "i",
            "target_files": ["../../etc/passwd"], "acceptance_check": "true",
            "status": "todo", "round": 0, "attempt": 0, "impl_version": 1,
            "cited_locations": [{"file": "../../etc/passwd"}], "dependencies": []}
    plan = _write_plan(repo, [], tasks_override=[task])
    result = plan_input.prepare_plan_task(repo, "HEAD", plan, "AUTO-T1",
                                          verify=_verify_ok([]))
    assert not result.ok
    assert result.refusal.kind == "malformed_plan"
    assert "escapes" in result.refusal.reason


def test_duplicate_json_keys_refused(repo):
    plan = repo / ".agent" / "plan.json"
    plan.write_text('{"goal": "a", "goal": "b", "tasks": []}')
    (repo / ".agent" / "plan.emitted").write_text("complete\n")
    result = plan_input.prepare_plan_task(repo, "HEAD", plan, "AUTO-T1",
                                          verify=_verify_ok([]))
    assert not result.ok
    assert result.refusal.kind == "malformed_plan"
    assert "duplicate key" in result.refusal.reason


# ── Target / emission / snapshot ─────────────────────────────────────────────

def test_wrong_recorded_target_refused(repo, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", _candidate(
        "Fix a", "Do it.", ["pkg/a.py"]))], base_dir=str(other.resolve()))
    assert not result.ok
    assert result.refusal.kind == "wrong_target"


def test_incomplete_emission_refused(repo):
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", _candidate(
        "Fix a", "Do it.", ["pkg/a.py"]))], marker="started")
    assert not result.ok
    assert result.refusal.kind == "partial_emission"


def test_malformed_marker_refused(repo):
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", _candidate(
        "Fix a", "Do it.", ["pkg/a.py"]))], marker="half")
    assert not result.ok
    assert result.refusal.kind == "partial_emission"


def test_absent_marker_only_explicit(repo):
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", _candidate(
        "Fix a", "Do it.", ["pkg/a.py"]))], marker=None, allow_unmarked=True)
    assert result.ok
    # Without the explicit-task allowance (list_eligible's marker rule) the same
    # plan is refused, and no marker is created or inferred.
    plan = _write_plan(repo, [_ready("AUTO-T1", _candidate(
        "Fix a", "Do it.", ["pkg/a.py"]))], marker=None)
    refused = plan_input.prepare_plan_task(repo, "HEAD", plan, "AUTO-T1",
                                           verify=_verify_ok([]),
                                           allow_unmarked=False)
    assert not refused.ok
    assert refused.refusal.kind == "no_marker"
    assert not (repo / ".agent" / "plan.emitted").exists()


def test_snapshot_changed_refused(repo, monkeypatch):
    result, _calls, plan = _prepared(repo, [_ready("AUTO-T1", _candidate(
        "Fix a", "Do it.", ["pkg/a.py"]))])

    def _sneaky(repo_path, sha):
        # Rewrite the plan between the first read and the re-read.
        plan.write_text(json.dumps({"goal": "changed"}))
        export = repo_path / "export"
        export.mkdir(exist_ok=True)
        return export

    monkeypatch.setattr(plan_input, "_export_commit", _sneaky)
    changed = plan_input.prepare_plan_task(repo, "HEAD", plan, "AUTO-T1",
                                           verify=_verify_ok([]))
    assert not changed.ok
    assert changed.refusal.kind == "snapshot_changed"


# ── Eligibility and dependency drift ─────────────────────────────────────────

def test_dependency_drift_refused(repo):
    dep = _candidate("Dep", "Dependency work.", ["pkg/a.py"], symbol="a")
    dep_ready = _ready("AUTO-T0", dep)
    dep_ready.candidate.title = "Dep"
    task = _ready("AUTO-T1", _candidate("Fix a", "Do it.", ["pkg/a.py"]),
                  deps=["AUTO-T0"])
    result, _calls, _plan = _prepared(repo, [dep_ready, task])
    assert not result.ok
    assert result.refusal.kind == "task_not_eligible"
    assert "AUTO-T0" in result.refusal.reason


def test_missing_dependency_refused(repo):
    task = _ready("AUTO-T1", _candidate("Fix a", "Do it.", ["pkg/a.py"]),
                  deps=["AUTO-T9"])
    result, _calls, _plan = _prepared(repo, [task])
    assert not result.ok
    assert result.refusal.kind == "task_not_eligible"
    assert "missing" in result.refusal.reason


def test_done_dependency_eligible(repo):
    dep = _ready("AUTO-T0", _candidate("Dep", "Dependency work.", ["pkg/a.py"]))
    task = _ready("AUTO-T1", _candidate("Fix a", "Do it.", ["pkg/a.py"]),
                  deps=["AUTO-T0"])
    result, _calls, _plan = _prepared(repo, [dep, task], statuses={"AUTO-T0": "done"})
    _assert_confirmed(result)


def test_completed_task_refused(repo):
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", _candidate(
        "Fix a", "Do it.", ["pkg/a.py"]))], statuses={"AUTO-T1": "done"})
    assert not result.ok
    assert result.refusal.kind == "task_not_eligible"


def test_blocked_task_refused(repo):
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", _candidate(
        "Fix a", "Do it.", ["pkg/a.py"]))], statuses={"AUTO-T1": "blocked"})
    assert not result.ok
    assert result.refusal.kind == "task_not_eligible"


def test_in_progress_task_refused(repo):
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", _candidate(
        "Fix a", "Do it.", ["pkg/a.py"]))], statuses={"AUTO-T1": "in_progress"})
    assert not result.ok
    assert result.refusal.kind == "task_not_eligible"
    assert "actively" in result.refusal.reason


# ── Verification outcomes stay distinct ──────────────────────────────────────

def test_rejected_vs_inconclusive_distinct(repo):
    """A genuine model rejection and a provider/technical failure are two
    different dispositions — never collapsed into one."""
    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])

    def reject(c, base, cfg):
        return Gate1Outcome(accepted=False, stage="presence",
                            reason="the claimed problem is already fixed",
                            technical=False)

    rejected, _calls, plan = _prepared(repo, [_ready("AUTO-T1", candidate)],
                                       verify=reject)
    assert not rejected.ok
    assert rejected.evidence.gate1_outcome == "rejected"

    def fail(c, base, cfg):
        return Gate1Outcome(accepted=False, stage="presence",
                            reason="LLM call failed: connection refused",
                            technical=True)

    inconclusive, _calls2, plan2 = _prepared(repo, [_ready("AUTO-T1", candidate)],
                                             verify=fail)
    assert not inconclusive.ok
    assert inconclusive.evidence.gate1_outcome == "inconclusive"


def test_new_file_exemption(repo):
    """A new-file request with no existing defect to confirm proceeds with the
    documented exemption and explicit structural evidence."""
    candidate = _candidate("Add tests", "Add tests/test_a.py.",
                           ["tests/test_a.py"], new_file=True)
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", candidate)])
    evidence = _assert_confirmed(result)
    assert evidence.new_file_exemption is True
    assert "new-file" in evidence.exemption_note


def test_skipped_presence_is_not_confirmed(repo):
    """An existence-only pass is never labelled proof that a defect exists."""
    def skip(c, base, cfg):
        return Gate1Outcome(accepted=True, stage="presence",
                            reason="existence check passed",
                            presence_skipped=True,
                            presence_skip_reason="[auto] task_mode='creative'")

    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", candidate)],
                                      verify=skip)
    assert not result.ok
    evidence = result.evidence
    assert evidence.gate1_outcome == "skipped"
    assert evidence.presence_skipped is True


def test_collect_usage_recorded(repo):
    def with_collect(c, base, cfg):
        return Gate1Outcome(accepted=True, stage="presence",
                            reason="presence check passed", collect_used=True,
                            collect_fresh=True, collect_status="fresh")

    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", candidate)],
                                      verify=with_collect)
    evidence = _assert_confirmed(result)
    assert evidence.collect_used is True
    assert evidence.collect_fresh is True


def test_stale_collect_never_verified(repo):
    """Stale collect data is recorded, never presented as verified evidence."""
    def stale(c, base, cfg):
        return Gate1Outcome(accepted=True, stage="presence",
                            reason="presence check passed", collect_used=True,
                            collect_fresh=False, collect_status="stale")

    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", candidate)],
                                      verify=stale)
    evidence = _assert_confirmed(result)
    assert evidence.collect_used is True
    assert evidence.collect_fresh is False
    assert evidence.collect_status == "stale"


def test_moved_source_citation(repo):
    """A citation whose file moved is visible — the excerpt and blob are empty,
    and the evidence records it rather than claiming an anchor."""
    def reject(c, base, cfg):
        return Gate1Outcome(accepted=False, stage="existence",
                            reason="cited file pkg/gone.py does not exist",
                            technical=False)

    candidate = _candidate("Fix gone", "Do it.", ["pkg/gone.py"])
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", candidate)],
                                      verify=reject)
    assert not result.ok
    assert result.evidence.gate1_outcome == "rejected"
    assert result.evidence.blob_ids == ()


def test_credentials_and_unrelated_not_in_evidence(repo):
    """The evidence record carries no credentials and no unrelated tasks."""
    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    result, _calls, _plan = _prepared(repo, [_ready("AUTO-T1", candidate)])
    evidence = _assert_confirmed(result)
    text = json.dumps(evidence.to_dict())
    assert "api_key" not in text
    assert "password" not in text
    assert "AUTO-T2" not in text


# ── list_eligible_tasks ──────────────────────────────────────────────────────

def test_list_eligible_tasks(repo):
    dep = _ready("AUTO-T0", _candidate("Dep", "Dependency work.", ["pkg/a.py"]))
    task = _ready("AUTO-T1", _candidate("Fix a", "Do it.", ["pkg/a.py"]),
                  deps=["AUTO-T0"])
    plan = _write_plan(repo, [dep, task], statuses={"AUTO-T0": "done"})
    eligible = plan_input.list_eligible_tasks(repo, plan, "HEAD")
    assert eligible == ["AUTO-T1"]


def test_list_eligible_excludes_unfinished_dep(repo):
    dep = _ready("AUTO-T0", _candidate("Dep", "Dependency work.", ["pkg/a.py"]))
    task = _ready("AUTO-T1", _candidate("Fix a", "Do it.", ["pkg/a.py"]),
                  deps=["AUTO-T0"])
    plan = _write_plan(repo, [dep, task])
    eligible = plan_input.list_eligible_tasks(repo, plan, "HEAD")
    assert "AUTO-T1" not in eligible  # its dependency is not done
    assert "AUTO-T0" in eligible      # a dep-less todo task is itself eligible


def test_list_eligible_incomplete_emission_empty(repo):
    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    plan = _write_plan(repo, [_ready("AUTO-T1", candidate)], marker="started")
    assert plan_input.list_eligible_tasks(repo, plan, "HEAD") == []


# ── cmd_plan_check ───────────────────────────────────────────────────────────

def _pc_args(repo, *, task=None, plan=None, config=None) -> argparse.Namespace:
    return argparse.Namespace(
        cmd="plan-check", target=str(repo), task=task, plan=plan,
        config=config, base="HEAD",
    )


def test_plan_check_missing_plan_exit_2(repo, capsys, monkeypatch):
    called = []
    monkeypatch.setattr(plan_input, "prepare_plan_task",
                        lambda *a, **k: called.append(a) or None)
    code = contest_cli.cmd_plan_check(_pc_args(repo))
    assert code == 2
    assert "no Auto plan" in capsys.readouterr().err


def test_plan_check_ready_exit_0(repo, capsys):
    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    _write_plan(repo, [_ready("AUTO-T1", candidate)])
    code = contest_cli.cmd_plan_check(_pc_args(repo))
    err = capsys.readouterr().err
    assert code == 0
    assert "ready" in err
    assert "AUTO-T1" in err


def test_plan_check_no_eligible_exit_2(repo, capsys):
    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    _write_plan(repo, [_ready("AUTO-T1", candidate)],
                statuses={"AUTO-T1": "done"})
    code = contest_cli.cmd_plan_check(_pc_args(repo))
    assert code == 2
    assert "no eligible" in capsys.readouterr().err


def test_plan_check_malformed_exit_1(repo, capsys):
    plan = repo / ".agent" / "plan.json"
    plan.write_text("{not json")
    code = contest_cli.cmd_plan_check(_pc_args(repo))
    assert code == 1
    assert "not valid JSON" in capsys.readouterr().err


def test_plan_check_selected_confirmed_exit_0(repo, capsys, monkeypatch):
    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    _write_plan(repo, [_ready("AUTO-T1", candidate)])

    calls = []

    def fake_prepare(target, source, plan_path, task_id, config, **kw):
        calls.append(task_id)
        evidence = PlanTaskEvidence(
            canonical_target=str(repo.resolve()), source_sha="HEAD",
            plan_sha256="x", task_id=task_id, title="Fix a",
            instruction="Do it.", target_files=("pkg/a.py",),
            acceptance_check=candidate.acceptance_check,
            gate1_outcome="confirmed", gate1_stage="presence",
            gate1_reason="presence check passed")
        return plan_input.PlanTaskResult(True, evidence=evidence)

    monkeypatch.setattr(plan_input, "prepare_plan_task", fake_prepare)
    code = contest_cli.cmd_plan_check(_pc_args(repo, task="AUTO-T1"))
    err = capsys.readouterr().err
    assert code == 0
    assert calls == ["AUTO-T1"]  # exactly the one-task verifier, no fallback
    assert "ready" in err


def test_plan_check_selected_rejected_exit_2(repo, capsys, monkeypatch):
    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    _write_plan(repo, [_ready("AUTO-T1", candidate)])

    def fake_prepare(target, source, plan_path, task_id, config, **kw):
        evidence = PlanTaskEvidence(
            canonical_target=str(repo.resolve()), source_sha="HEAD",
            plan_sha256="x", task_id=task_id, title="Fix a",
            instruction="Do it.", target_files=("pkg/a.py",),
            acceptance_check=candidate.acceptance_check,
            gate1_outcome="rejected", gate1_stage="presence",
            gate1_reason="already fixed")
        return plan_input.PlanTaskResult(True, evidence=evidence)

    monkeypatch.setattr(plan_input, "prepare_plan_task", fake_prepare)
    code = contest_cli.cmd_plan_check(_pc_args(repo, task="AUTO-T1"))
    assert code == 2
    assert "NOT ready" in capsys.readouterr().err


def test_plan_check_prints_exact_ini_keys(repo, capsys, tmp_path):
    """Collection or Auto consumption disabled prints the exact key to set."""
    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    _write_plan(repo, [_ready("AUTO-T1", candidate)])
    config = tmp_path / "host.ini"
    config.write_text("[collect]\nenabled = false\nuse_in_auto = false\n")
    code = contest_cli.cmd_plan_check(_pc_args(repo, config=str(config)))
    err = capsys.readouterr().err
    assert code == 0
    assert "[collect] enabled = true" in err
    assert "[collect] use_in_auto = true" in err


def test_plan_check_secret_canary(repo, capsys, tmp_path):
    """Never print credentials or raw config."""
    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    _write_plan(repo, [_ready("AUTO-T1", candidate)])
    config = tmp_path / "host.ini"
    config.write_text("[collect]\nenabled = true\nuse_in_auto = true\n"
                      "[api]\napi_key = SUPER-SECRET-KEY-123\n")
    code = contest_cli.cmd_plan_check(_pc_args(repo, config=str(config)))
    err = capsys.readouterr().err
    assert code == 0
    assert "SUPER-SECRET-KEY-123" not in err


def test_plan_check_zero_model_calls_and_no_writes(repo, capsys, monkeypatch):
    """Without `--task` no model is called and nothing is written."""
    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    plan = _write_plan(repo, [_ready("AUTO-T1", candidate)])
    before = plan.read_text()
    calls = []

    def fake_prepare(*a, **k):
        calls.append(a)
        return plan_input.PlanTaskResult(True, evidence=None)

    monkeypatch.setattr(plan_input, "prepare_plan_task", fake_prepare)
    code = contest_cli.cmd_plan_check(_pc_args(repo))
    assert code == 0
    assert calls == []  # zero verifier calls
    assert plan.read_text() == before  # no write to the plan
    # The target tree is unchanged.
    status = _git(repo, "status", "--porcelain")
    assert status == ""


def test_plan_check_command_order_and_quoted_paths(tmp_path, capsys):
    """The no-plan guidance shows collection before planning, marks the goal
    placeholder, and shell-quotes a path with a space."""
    repo = tmp_path / "repo with space"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "T")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    code = contest_cli.cmd_plan_check(_pc_args(repo))
    err = capsys.readouterr().err
    assert code == 2
    assert "no Auto plan" in err
    # Collection comes first, planning second; the goal is a marked placeholder.
    collect_at = err.find("--collect --check")
    auto_at = err.find('--auto "YOUR GOAL"')
    check_at = err.find("plan-check --target")
    assert 0 <= collect_at < auto_at < check_at
    # A path with a space is shell-quoted (the whole path is single-quoted).
    assert "'" in err and "repo with space'" in err


def test_plan_check_custom_plan_path(repo, tmp_path, capsys):
    """A custom `--plan` path is used, never the default under `.agent/`."""
    candidate = _candidate("Fix a", "Do it.", ["pkg/a.py"])
    custom = tmp_path / "custom-plan.json"
    custom.write_text(json.dumps({
        "goal": "g", "base_dir": str(repo.resolve()),
        "tasks": [{
            "id": "AUTO-T1", "title": "Fix a", "instruction": "Do it.",
            "target_files": ["pkg/a.py"], "acceptance_check": "true",
            "status": "todo", "round": 0, "attempt": 0, "impl_version": 1,
            "cited_locations": [{"file": "pkg/a.py"}], "dependencies": [],
        }],
    }))
    (repo / ".agent" / "plan.emitted").write_text("complete\n")
    code = contest_cli.cmd_plan_check(_pc_args(repo, plan=str(custom)))
    err = capsys.readouterr().err
    assert code == 0
    assert "custom-plan.json" in err or "AUTO-T1" in err


def test_missing_plan_shows_settings_without_refresh(repo, tmp_path, capsys, monkeypatch):
    """Report disabled inputs even without a plan, without entering Auto."""
    from tools.auto import collect_bridge

    config = tmp_path / "host.ini"
    config.write_text("[collect]\nenabled=false\nuse_in_auto=false\n"
                      "auto_refresh_between_tasks=true\n[architect]\nprobe_enabled=false\n")
    monkeypatch.setattr(collect_bridge, "make_collect_bridge",
                        lambda *a, **k: pytest.fail("readiness entered Auto"))
    assert contest_cli.cmd_plan_check(_pc_args(repo, config=str(config))) == 2
    err = capsys.readouterr().err
    for setting in ("[collect] enabled", "[collect] use_in_auto", "[architect] probe_enabled"):
        assert err.index(setting + " = true") < err.index("--collect --check")


def test_plan_check_recognizes_real_collect_output(repo, monkeypatch):
    """Freshness uses the producer's manifest and never enters Auto."""
    from tools.collect.cli import action_collect
    from tools.auto import collect_bridge

    cfg = contest_cli._host_config("")
    action_collect(repo, config=cfg, llm_call=None)
    monkeypatch.setattr(collect_bridge, "make_collect_bridge",
                        lambda *a, **k: pytest.fail("readiness entered Auto"))
    facts = contest_cli._collect_readiness(repo, cfg, None, "code")
    assert facts["present"] and facts["status"] == "fresh"
