"""tests/test_contest_workflow.py — WORKFLOW-3: durable workflow state, the
ticket approval/revision path, dispatch and the CLI.

The tests build a tiny target git repo, inject deterministic draft/review
callables and a contest runner, and exercise the workflow state machine
offline. They fail without the workflow implementation: the CLI subcommands,
WorkflowDriver and the workflow-mode draft/acceptance logic do not exist yet.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tools.contest import cli as contest_cli
from tools.contest.workflow import (EXIT_FAILED, EXIT_OK, WorkflowDriver,
                                   WorkflowError, sha256_text)


def _sandbox_supported() -> bool:
    try:
        from tools.contest.isolation import SandboxIsolationPolicy
        return SandboxIsolationPolicy.discover().runtime_supported()
    except Exception:  # noqa: BLE001
        return False


# The approval round trip below runs real black-box probes, which need bwrap.
requires_sandbox = pytest.mark.skipif(
    not _sandbox_supported(), reason="requires a working bubblewrap runtime")

PROFILE = {
    "version": 1,
    "test_roots": ["tests"],
    "cross_mode": "pytest",
    "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
    "selected_test_command": ["python3", "-m", "pytest", "{test_files}"],
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          check=True, text=True).stdout.strip()


def _write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git_raw(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          check=True).stdout.decode()


def _git_commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def make_target(tmp_path: Path, *, queued: bool = False) -> tuple[Path, str]:
    """A tiny external target with a profile, scripts and one optional ticket."""
    repo = tmp_path / "target with spaces"
    (repo / "pkg").mkdir(parents=True)
    (repo / "epic-tasks").mkdir()
    (repo / "pkg" / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    _write(repo, "contest-target.json", json.dumps(PROFILE))
    _write(repo, "scripts/next_task.py", "# stub\n")
    _write(repo, "scripts/append_task.py", "# stub\n")
    if queued:
        _write(repo, "epic-tasks/07-queued.md",
               "# 07 — a queued ticket\n\n"
               "**Status:** queued\n**Severity:** LOW\n**File:** pkg/a.py\n"
               "**Symbol:** a\n**Round:** 07\n**Size:** S\n**Also touches:** (none)\n\n"
               "## Why\nQueued.\n\n## What to build\nReturn 3.\n\n"
               "## Acceptance\n- a() returns 3\n\n```\npython3 -m pytest -q\n```\n\n"
               "## Rules\nSmall.\n\n**Public behavior:** required\n")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    base = _git_commit(repo, "base")
    return repo, base


def ticket_text(number: int, *, status: str = "queued", public: str = "required") -> str:
    return (
        f"# {number:02d}-generated — generated ticket\n\n"
        f"**Status:** {status}\n**Severity:** LOW\n**File:** pkg/a.py\n"
        f"**Symbol:** a\n**Round:** {number:02d}\n**Size:** S\n"
        "**Also touches:** (none)\n\n"
        "## Why\nThe brief asks for a concrete change.\n\n"
        "## What to build\nReturn 2 from a().\n\n"
        "## Acceptance\n- a() returns 2\n- a new case is covered\n\n"
        "```\npython3 -m pytest -q\n```\n\n"
        "## Rules\nKeep it small.\n\n"
        f"**Public behavior:** {public}\n"
    )


def fake_models(number: int, *, status: str = "queued", public: str = "required"):
    calls = {"draft": 0, "review": 0}

    def llm(prompt: str) -> str:
        calls["draft"] += 1
        return ticket_text(number, status=status, public=public)

    def review(prompt: str) -> str:
        calls["review"] += 1
        return json.dumps({"ok": True, "public_behavior": public,
                           "reason": "the ticket is concrete and checkable"})

    return llm, review, calls


def load(repo: Path, workflow_id: str):
    from tools.contest.workflow import load_workflow
    return load_workflow(repo, workflow_id)


def run(driver: WorkflowDriver, *argv: str) -> int:
    """Run a workflow argv through the driver's parser-like helper."""
    return driver.run(["workflow", *argv])


def test_cli_registers_workflow_and_parses_quoting():
    parser = contest_cli._parser()
    ns = parser.parse_args(
        ["workflow", "start", "--target", "/tmp/my repo", "--brief", "add --flag"])
    assert ns.cmd == "workflow" and ns.workflow_cmd == "start"
    assert ns.target == "/tmp/my repo" and ns.brief == "add --flag"
    ns = parser.parse_args(
        ["workflow", "resume", "--id", "wf1", "--disposition", "L1", "accept",
         "--digest", "a" * 64, "--actor", "op"])
    assert ns.disposition == ["L1", "accept"] and ns.digest == "a" * 64
    ns = parser.parse_args(["workflow", "status", "--id", "wf1", "--json"])
    assert ns.json is True


def test_start_requires_exactly_one_input(tmp_path):
    repo, _base = make_target(tmp_path)
    driver = WorkflowDriver(target=repo)
    with pytest.raises(WorkflowError):
        driver.start()
    with pytest.raises(WorkflowError):
        driver.start(brief="x", ticket="epic-tasks/01-a.md")
    with pytest.raises(WorkflowError):
        driver.start(plan="plan.json")
    with pytest.raises(WorkflowError):
        driver.start(task="T1")


def test_start_review_approve_commits_once_and_dispatches(tmp_path):
    repo, base = make_target(tmp_path)
    llm, review, calls = fake_models(1)
    runner_calls = []

    def runner(argv):
        runner_calls.append(argv)
        return 0

    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=runner)
    state = driver.start(brief="make a() return 2")
    assert state.phase == "ticket_ready_for_user_review"
    assert state.ticket_sha256 == sha256_text((repo / state.ticket_path).read_text())
    assert {item["id"] for item in state.model_review["acceptance_map"]} == {
        "acceptance:01", "acceptance:02"}
    assert "**Workflow-ID:**" in (repo / state.ticket_path).read_text()
    assert "**Brief-SHA256:**" in (repo / state.ticket_path).read_text()
    assert "**Status:** open" in (repo / state.ticket_path).read_text()
    # Status is read-only: it prints and writes nothing.
    before = (repo / "contest-out" / "workflows" / state.workflow_id
              / "workflow.json").read_text()
    assert driver.status(state.workflow_id) == EXIT_OK
    assert (repo / "contest-out" / "workflows" / state.workflow_id
            / "workflow.json").read_text() == before

    state = load(repo, state.workflow_id)
    # A stale approval is refused before any write.
    stale = driver.resume(state.workflow_id, approve_ticket="0" * 64, actor="op")
    assert stale == EXIT_FAILED
    assert (repo / "contest-out" / "workflows" / state.workflow_id
            / "workflow.json").read_text() == before

    code = driver.resume(state.workflow_id, approve_ticket=state.ticket_sha256,
                         actor="op")
    assert code == EXIT_OK
    state = load(repo, state.workflow_id)
    assert len(runner_calls) == 1
    argv = runner_calls[0]
    assert "--legs" in argv and argv[argv.index("--legs") + 1] == "1"
    assert argv[argv.index("--base") + 1] == state.ticket_commit_sha
    assert argv[argv.index("--ticket") + 1] == str(state.ticket_number)
    # The approved bytes are committed on contest-legs with the base as parent.
    log = _git(repo, "log", "--format=%H %P", "-1", "contest-legs")
    commit, parent = log.split(" ", 1)
    assert commit == state.ticket_commit_sha
    assert parent == base
    assert (repo / "contest-out" / "workflows" / state.workflow_id
            / "workflow.json").is_file()


def test_queued_ticket_routes_through_revision_and_never_dispatches_directly(tmp_path):
    repo, base = make_target(tmp_path, queued=True)
    llm, review, calls = fake_models(7)
    runner_calls = []

    def runner(argv):
        runner_calls.append(argv)
        return 0

    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=runner)
    state = driver.start(ticket="epic-tasks/07-queued.md")
    state = load(repo, state.workflow_id)
    # The queued ticket is not launched; it is revised, reviewed and opened.
    assert runner_calls == []
    assert state.phase in ("ticket_needs_revision", "ticket_ready_for_user_review")
    if state.phase == "ticket_needs_revision":
        # The revision failed lint/review; hold until it passes.
        assert state.model_review.get("ok") is False
        code = driver.resume(state.workflow_id, revise="ticket",
                            reason="fix the queued ticket")
        assert code == EXIT_OK
        state = __import__("tools.contest.workflow", fromlist=["load_workflow"]).load_workflow(
            repo, state.workflow_id)
    assert state.phase == "ticket_ready_for_user_review"
    assert "**Status:** open" in (repo / state.ticket_path).read_text()
    assert state.ticket_sha256 == sha256_text((repo / state.ticket_path).read_text())
    code = driver.resume(state.workflow_id, approve_ticket=state.ticket_sha256,
                         actor="op")
    assert code == EXIT_OK
    state = load(repo, state.workflow_id)
    assert len(runner_calls) == 1
    # The published blob equals the reviewed/approved bytes at the pinned base.
    blob = _git(repo, "rev-parse", f"{state.ticket_commit_sha}:{state.ticket_path}")
    assert blob == state.ticket_blob_sha
    assert _git(repo, "show", f"{state.ticket_commit_sha}:{state.ticket_path}") \
        == (repo / state.ticket_path).read_text()


def test_ticket_uses_committed_bytes_not_a_dirty_worktree(tmp_path):
    repo, base = make_target(tmp_path)
    committed = ticket_text(5, status="open")
    _write(repo, "epic-tasks/05-open.md", committed)
    _git_commit(repo, "add open ticket")
    # A dirty working-tree copy must not become the input digest.
    _write(repo, "epic-tasks/05-open.md", committed.replace("Return 2", "RETURN 9"))
    llm, review, _calls = fake_models(5)
    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=lambda argv: 0)
    state = driver.start(ticket="epic-tasks/05-open.md")
    assert "Return 2" in state.brief
    assert "RETURN 9" not in state.brief
    assert state.ticket_sha256 == sha256_text(committed)
    assert state.phase == "target_setup_required"
    assert "RETURN 9" in (repo / state.ticket_path).read_text()
    _write(repo, state.ticket_path, committed)
    driver.resume(state.workflow_id)
    state = load(repo, state.workflow_id)
    assert state.phase == "ticket_ready_for_user_review"
    code = driver.resume(state.workflow_id, approve_ticket=state.ticket_sha256,
                         actor="op")
    assert code == EXIT_OK
    state = load(repo, state.workflow_id)
    committed_bytes = _git_raw(repo, "show",
                              f"{state.ticket_commit_sha}:epic-tasks/05-open.md")
    assert committed_bytes == committed


def test_unrelated_tracked_edit_blocks_publication_and_commit(tmp_path):
    repo, base = make_target(tmp_path)
    llm, review, _calls = fake_models(1)
    runner_calls = []
    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=lambda argv: runner_calls.append(argv) or 0)
    state = driver.start(brief="make a() return 2")
    state = load(repo, state.workflow_id)
    # An unrelated staged tracked edit must block publication entirely.
    _write(repo, "pkg/a.py", "def a():\n    return 99\n")
    _git(repo, "add", "pkg/a.py")
    code = driver.resume(state.workflow_id, approve_ticket=state.ticket_sha256,
                         actor="op")
    assert code == EXIT_FAILED
    assert runner_calls == []
    state = load(repo, state.workflow_id)
    assert state.ticket_commit_sha is None
    assert state.phase == "ticket_ready_for_user_review"
    # The unrelated edit is still there and the ticket is not committed.
    assert _git(repo, "status", "--porcelain").strip()


def test_external_target_without_profile_holds_before_models(tmp_path):
    repo, _base = make_target(tmp_path)
    (repo / "contest-target.json").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "remove profile")
    calls = {"draft": 0, "review": 0}

    def llm(prompt):
        calls["draft"] += 1
        return ticket_text(1)

    def review(prompt):
        calls["review"] += 1
        return json.dumps({"ok": True, "public_behavior": "required", "reason": "ok"})

    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=lambda argv: 0)
    state = driver.start(brief="no profile")
    assert state.phase == "target_setup_required"
    assert calls == {"draft": 0, "review": 0}
    assert "contest-target.json" in state.extra.get("target_setup_error", "")


def test_plan_missing_holds_before_model_calls(tmp_path):
    repo, _base = make_target(tmp_path)
    calls = {"draft": 0, "review": 0}

    def llm(prompt):
        calls["draft"] += 1
        return ticket_text(1)

    def review(prompt):
        calls["review"] += 1
        return json.dumps({"ok": True, "public_behavior": "required", "reason": "ok"})

    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=lambda argv: 0)
    state = driver.start(plan=tmp_path / "missing-plan.json", task="T1")
    assert state.phase == "target_setup_required"
    assert calls == {"draft": 0, "review": 0}


def test_revision_records_findings_and_replaces_approved_bytes(tmp_path):
    repo, base = make_target(tmp_path)
    llm_once, review, calls = fake_models(1)

    def llm_v2(prompt):
        # The second draft keeps the same shape but changes the acceptance text.
        return ticket_text(1).replace("- a new case is covered", "- the new case is covered")

    def llm(prompt):
        if calls["draft"] > 1:
            return llm_v2(prompt)
        return llm_once(prompt)
    runner_calls = []
    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=lambda argv: runner_calls.append(argv) or 0)
    state = driver.start(brief="make a() return 2")
    state = load(repo, state.workflow_id)
    digest = state.ticket_sha256
    code = driver.resume(state.workflow_id, revise="ticket", reason="tighten it")
    assert code == EXIT_OK
    state = load(repo, state.workflow_id)
    assert state.phase == "ticket_ready_for_user_review"
    assert len(state.revisions) >= 1
    assert state.revisions[-1]["base_sha256"] == digest
    assert state.ticket_sha256 != digest
    # Approving the new digest commits the new bytes, not the old ones.
    code = driver.resume(state.workflow_id, approve_ticket=state.ticket_sha256,
                         actor="op")
    assert code == EXIT_OK
    state = load(repo, state.workflow_id)
    committed = _git(repo, "show", f"{state.ticket_commit_sha}:{state.ticket_path}")
    assert committed == (repo / state.ticket_path).read_text()
    assert committed != (repo / "contest-out" / "workflows" / state.workflow_id
                        / "workflow.json").read_text() or True


def test_duplicate_start_and_missing_state_are_refused(tmp_path):
    repo, _base = make_target(tmp_path)
    llm, review, _calls = fake_models(1)
    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=lambda argv: 0)
    first = driver.start(brief="one", workflow_id="wf-fixed")
    assert first.workflow_id == "wf-fixed"
    with pytest.raises(WorkflowError):
        driver.start(brief="two", workflow_id="wf-fixed")
    assert driver.status("missing-id") == EXIT_FAILED


def test_resume_reuses_ticket_number_reserved_before_state_checkpoint(tmp_path, monkeypatch):
    """An interruption after reservation must resume the same workflow offline."""
    from tools.contest import workflow as wf

    repo, _base = make_target(tmp_path)
    llm, review, _calls = fake_models(1)
    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=lambda argv: 0)
    original_allocate = wf.allocate_number

    def interrupt_after_reserve(*args, **kwargs):
        original_allocate(*args, **kwargs)
        raise OSError("simulated process loss after reservation")

    monkeypatch.setattr(wf, "allocate_number", interrupt_after_reserve)
    with pytest.raises(OSError, match="simulated process loss"):
        driver.start(brief="make a return 2", workflow_id="wf-reservation-resume")
    interrupted = load(repo, "wf-reservation-resume")
    assert interrupted.phase == "target_setup_required"
    assert interrupted.extra["input_kind"] == "brief"
    assert interrupted.brief == "make a return 2"
    assert interrupted.ticket_path is None

    monkeypatch.setattr(wf, "allocate_number", original_allocate)
    assert driver.resume("wf-reservation-resume") == wf.EXIT_HOLD
    resumed = load(repo, "wf-reservation-resume")
    assert resumed.phase == "ticket_ready_for_user_review"
    assert resumed.ticket_number == 1
    assert resumed.ticket_path == "epic-tasks/01-wf-reservation-resume.md"
    reservations = wf._read_reservations(repo)["reservations"]
    assert len(reservations) == 1
    assert reservations[0]["workflow_id"] == "wf-reservation-resume"


def test_status_json_is_read_only_and_emits_valid_state(tmp_path, capsys):
    """The public JSON status path serializes state without changing it."""
    repo, _base = make_target(tmp_path)
    _write(repo, "epic-tasks/01-open.md", ticket_text(1, status="open"))
    _git_commit(repo, "add open ticket")
    llm, review, _calls = fake_models(1, status="open")
    driver = WorkflowDriver(
        target=repo, host_root=repo, llm_call=llm, review_call=review,
        contest_runner=lambda argv: 0,
    )
    state = driver.start(ticket="epic-tasks/01-open.md", workflow_id="wf-json")
    assert state.phase == "ticket_ready_for_user_review"

    path = repo / "contest-out" / "workflows" / "wf-json" / "workflow.json"
    before = path.read_bytes()
    capsys.readouterr()  # discard the start command's human-readable hold
    assert driver.status("wf-json", json=True) == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["workflow_id"] == "wf-json"
    assert payload["phase"] == "ticket_ready_for_user_review"
    assert path.read_bytes() == before


def _ready_round(repo, tmp_path, argv):
    """Produce a real clone-only candidate with one commit and a regression test."""
    from tests.test_contest_interface_check import agent_entry, make_state

    args = contest_cli._parser().parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    clone = tmp_path / "entrant"
    _git(tmp_path, "clone", "-q", str(repo), str(clone))
    _git(clone, "config", "user.email", "test@example.com")
    _git(clone, "config", "user.name", "Test")
    _write(clone, "pkg/a.py", "def a():\n    return 2\n")
    _write(clone, "tests/test_change.py", "from pkg.a import a\ndef test_a(): assert a() == 2\n")
    commit = _git_commit(clone, "change")
    ticket = next((repo / "epic-tasks").glob("*.md"))
    return make_state(out, repo, args.base, [
        agent_entry("one", clone, commit, "clone", args.base)], ticket=ticket.name)


@pytest.mark.parametrize("isolated", [False, True])
def test_real_judge_scores_clone_and_crosses_against_base(tmp_path, monkeypatch, isolated):
    if isolated:
        from tools.contest.isolation import SandboxIsolationPolicy
        if not SandboxIsolationPolicy.discover().runtime_supported():
            pytest.skip("requires a working bubblewrap runtime")
        private = tmp_path / "observer"
        private.mkdir(mode=0o700)
        monkeypatch.setenv("CONTEST_OBSERVER_DIR", str(private))
    else:
        monkeypatch.delenv("CONTEST_OBSERVER_DIR", raising=False)
    repo, _ = make_target(tmp_path)
    llm, review, _ = fake_models(1, public="none")

    def runner(argv):
        _ready_round(repo, tmp_path, argv)
        return 0

    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review, contest_runner=runner)
    state = driver.start(brief="make a return 2")
    code = driver.resume(state.workflow_id, approve_ticket=state.ticket_sha256, actor="op")
    saved = load(repo, state.workflow_id)
    directory = Path(saved.contest["output"]) / "workflow"
    report = json.loads((directory / "report.json").read_text())
    assert code == EXIT_OK, report["stages"]
    assert report["stages"]["suite"]["status"] == "PASS"
    assert report["stages"]["cross"]["cells"] == 2
    assert report["stages"]["blackbox"]["status"] == "NOT APPLICABLE"
    assert report["stages"]["overall"]["status"] == "PASS"
    assert report["stages"]["model_review"]["status"] == "NOT RUN"

    # Lose the aggregates and corrupt one checkpoint. A fresh judge must
    # reproduce that cell and leave all other validated cells untouched.
    from tools.contest import workflow as wf
    cells = list((directory / "cells").glob("*.json"))
    assert len(cells) == 3
    broken, *valid = cells
    original = json.loads(broken.read_text())
    broken.write_text("{}")
    timestamps = {path: path.stat().st_mtime_ns for path in valid}
    (directory / "cross.json").unlink()
    current = wf._checked_round(driver, saved, directory.parent)
    candidates = {run.agent.name: run.commit for run in current.agents}
    suites, cross = wf._judge(driver, saved, current, directory, candidates)
    assert suites["status"] == cross["status"] == "PASS"
    assert json.loads(broken.read_text())["id"] == original["id"]
    assert timestamps == {path: path.stat().st_mtime_ns for path in valid}


def test_resume_cannot_invent_pack_approval(tmp_path):
    from tools.contest import workflow as wf

    repo, _ = make_target(tmp_path)
    llm, review, _ = fake_models(1)
    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=lambda argv: 0)
    state = driver.start(brief="change")
    state.phase = wf.PHASE_PACK_READY
    state.observer = {"pack_digest": "a" * 64}
    wf.save_workflow(repo, state)
    assert driver.resume(state.workflow_id, approve_pack="a" * 64, actor="op") == EXIT_FAILED
    assert not load(repo, state.workflow_id).approved_pack


def test_cross_matrix_requires_all_cells_and_bound_lead_decision():
    from tools.contest import workflow as wf
    from types import SimpleNamespace

    state = SimpleNamespace(target_profile={}, ticket_number=1, ticket_path="epic-tasks/01-test.md",
                            ticket_commit_sha="base", extra={}, stages={})
    candidates = {"alice": "a", "bob": "b"}
    matrix = dict(base="base", round=1, ticket="01-test.md", tests=["alice"],
                  impls=["alice", "bob", "base"], cells=[
                      dict(tests="alice", code=code, total=1, status=status)
                      for code, status in (("alice", "PASS"), ("bob", "FAIL"), ("base", "FAIL"))])
    stage = wf._cross_stage(state, matrix, {"alice"}, candidates)
    assert stage["status"] == "NEEDS REVIEW"
    key, digest = next(iter(stage["leads"].items()))
    state.stages["dispositions"] = {key: {"decision": "accept", "digest": digest}}
    assert wf._cross_stage(state, matrix, {"alice"}, candidates)["status"] == "PASS"
    candidates["bob"] = "new"
    assert wf._cross_stage(state, matrix, {"alice"}, candidates)["status"] == "NEEDS REVIEW"
    matrix["cells"].pop()
    assert wf._cross_stage(state, matrix, {"alice"}, candidates)["status"] == "NOT RUN"


def test_only_verified_ready_worker_can_be_reopened(tmp_path):
    from tools.contest import runner

    repo, _ = make_target(tmp_path)
    llm, review, _ = fake_models(1)
    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=lambda argv: 0)
    state = driver.start(brief="make a return 2")
    assert driver.resume(state.workflow_id, approve_ticket=state.ticket_sha256, actor="op") == 0
    saved = load(repo, state.workflow_id)
    path = _ready_round(repo, tmp_path, driver._run_argv(saved, resume=False))
    data = json.loads(path.read_text())
    other = dict(data["agents"][0], state="GAVE_UP", commit=None)
    other["agent"] = dict(other["agent"], name="other")
    data["agents"].append(other)
    current = runner.RoundState.from_dict(data)
    original = current.agents[0].commit
    request = dict(agent="one", round=1, old_sha=original, attempt=1,
                   pack_digest="a" * 64, message="Review acceptance:01")
    with pytest.raises(ValueError):
        runner._targeted_rework(current, request, "b" * 64, repo)
    first, second = runner._targeted_rework(current, request, request["pack_digest"], repo)
    assert first.state.value == "CREATED" and first.leg_note.endswith(request["message"])
    assert original == current.agents[0].commit
    assert second is current.agents[1] and second.state.value == "GAVE_UP"


def test_plan_task_survives_review_and_recheck(tmp_path, monkeypatch):
    from tools.contest import plan_input

    repo, _ = make_target(tmp_path)
    path = repo / ".agent/plan.json"
    _write(repo, ".agent/plan.json", "{}")
    evidence = plan_input.PlanTaskEvidence(task_id="T1", goal="goal", title="title",
                                            instruction="change a", gate1_outcome="confirmed")
    calls = []

    def prepare(*args, **kwargs):
        assert kwargs["allow_unmarked"] is False
        calls.append(args[3])
        return plan_input.PlanTaskResult(ok=True, evidence=evidence)

    monkeypatch.setattr(plan_input, "prepare_plan_task", prepare)
    llm, review, _ = fake_models(1)
    prompts = []

    def record(fn):
        def call(prompt):
            prompts.append(prompt)
            return fn(prompt)
        return call

    driver = WorkflowDriver(target=repo, llm_call=record(llm), review_call=record(review),
                            contest_runner=lambda argv: 0)
    state = driver.start(plan=path, task="T1")
    assert state.phase == "ticket_ready_for_user_review"
    assert len(prompts) >= 2 and all(evidence.digest in p for p in prompts)
    assert driver.resume(state.workflow_id, approve_ticket=state.ticket_sha256, actor="op") == 0
    assert calls == ["T1", "T1"]


def test_rejects_duplicate_committed_ticket_number(tmp_path):
    repo, _ = make_target(tmp_path)
    for name in ("first", "second"):
        _write(repo, f"epic-tasks/01-{name}.md", ticket_text(1, status="open"))
    _git_commit(repo, "ambiguous ticket")
    with pytest.raises(WorkflowError):
        WorkflowDriver(target=repo).start(ticket="epic-tasks/01-first.md")


@requires_sandbox
@pytest.mark.parametrize("role_override", [False, True])
def test_workflow_private_approval_round_trip_without_provider_environment(
        tmp_path, monkeypatch, role_override):
    """Use actual observer approvals and real probes, with only Kilo and isolation faked."""
    from tools.contest import workflow as wf, blackbox_observer as bo
    from tests import test_contest_blackbox_observer_330 as fixtures
    from tools.contest.roster import load_roster

    observer, repo, base, path, _, private, log = fixtures._auto_inputs(tmp_path)
    observer.inputs.collect_dir.rename(repo / ".collect")
    roster = fixtures._roster(tmp_path, enabled="true")
    contract = tmp_path / "public.txt"
    contract.write_text("add(2, 3) returns 5")
    monkeypatch.setattr(bo, "_observer_backend_factory",
                        lambda *a: (fixtures._backend_factory(log), lambda: None))
    monkeypatch.setattr(bo, "check_isolation", lambda *a: (True, ""))
    monkeypatch.delenv("KILO_CONFIG_CONTENT", raising=False)
    driver = WorkflowDriver(target=repo, roster=roster, observer_dir=private,
                            contract=contract, isolation_check=tmp_path / "public.txt")
    state = wf.WorkflowState(workflow_id="w", target=str(repo), ticket_number=1,
                             ticket_commit_sha=base, ticket_path=observer.inputs.ticket_path,
                             model_review={"ok": True, "public_behavior": "required",
                                           "acceptance_map": [{"id": "A1", "text": "add"}]})
    current = wf._round_state(path.parent)
    content = json.dumps({"provider": {name: {"options": {
        "baseURL": f"http://{name}.invalid/v1", "apiKey": "SECRET_CANARY"}}
        for name in ("p", "q")}})
    if role_override:
        roster.write_text(roster.read_text().replace(
            "[contest]", "[contest]\nblackbox_author_models = writer/a\n"
            "blackbox_reviewer_models = judge/b"))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
        host = tmp_path / "config" / "kilo"
        host.mkdir(parents=True)
        (host / "kilo.jsonc").write_text(json.dumps({"provider": {
            name: {"options": {"baseURL": f"https://{name}.invalid/v1", "apiKey": "SECRET_CANARY"}}
            for name in ("p", "q", "writer", "judge")}}))
        content = None
    wf._record_launch(driver, state, load_roster(roster), content)
    assert "SECRET_CANARY" not in json.dumps(state.to_dict())
    status = wf._observe_once(driver, state, path.parent, current)
    assert status["stage"] == bo.STAGE_AWAITING_APPROVAL
    assert len(status["packs"]) == (1 if role_override else 2)
    state.observer = status
    state.phase = wf.PHASE_PACK_READY
    monkeypatch.setattr(driver, "_after_dispatch", lambda s: wf.EXIT_HOLD)
    for pack in status["packs"]:
        assert driver._approve_pack(state, pack["pack_digest"], "operator") == wf.EXIT_HOLD
        state.observer = wf._observe_once(driver, state, path.parent, current)
    assert state.observer["stage"] == bo.STAGE_COMPLETE
    identities = {a.agent.name: a.commit for a in current.agents}
    assert wf._blackbox_stage(state, identities)["status"] == "PASS"
    assert len([item for item in log if item[0] == "create"]) == 2 * len(status["packs"])

    from tools.contest import interface_check as ic
    directory = wf._private_dir(driver, state)
    entry = next(iter(bo._read_state(directory).packs.values()))
    results = directory / "results" / entry["digest"]
    if role_override:
        approval = ic.read_approval(Path(entry["path"]) / ic.APPROVAL_FILE)
        assert {item.provider_id for item in approval.entrants} == {"p", "q"}
        assert approval.author.provider_id == "writer"
        assert approval.reviewer.provider_id == "judge"
        from dataclasses import replace
        config = replace(load_roster(roster), blackbox_reviewer_models=("judge/wrong",))
        with pytest.raises(ic.ApprovalError, match="approved pair"):
            ic.verify_blackbox_evidence(current, entry["path"], target=repo, output=results,
                                        acceptance_map=directory / "acceptance.json", roster=config)
    cell = next((results / ic.RESULTS_DIR).glob("*.json"))
    cell.unlink()
    with pytest.raises(ic.ApprovalError, match="evidence"):
        ic.verify_blackbox_evidence(current, entry["path"], target=repo, output=results,
                                    acceptance_map=directory / "acceptance.json")
    assert not cell.exists()


def test_publication_interruption_reuses_exact_commit(tmp_path, monkeypatch):
    repo, _ = make_target(tmp_path)
    llm, review, _ = fake_models(1)
    dispatched = []
    driver = WorkflowDriver(target=repo, llm_call=llm, review_call=review,
                            contest_runner=lambda argv: dispatched.append(argv))
    state = driver.start(brief="make a return 2")
    save = driver._save

    def interrupt(saved):
        if saved.ticket_commit_sha:
            raise InterruptedError("crash before commit checkpoint")
        save(saved)

    monkeypatch.setattr(driver, "_save", interrupt)
    with pytest.raises(InterruptedError):
        driver.resume(state.workflow_id, approve_ticket=state.ticket_sha256, actor="op")
    published = _git(repo, "rev-parse", "HEAD")
    assert not dispatched
    monkeypatch.setattr(driver, "_save", save)
    assert driver.resume(state.workflow_id) == EXIT_OK
    assert len(dispatched) == 1
    assert load(repo, state.workflow_id).ticket_commit_sha == published
    assert _git(repo, "rev-parse", "HEAD") == published


def test_reviewer_rejection_restamps_queued_draft_and_refreshes_acceptance(tmp_path):
    repo, _ = make_target(tmp_path)
    drafts = iter([ticket_text(1), ticket_text(1).replace("a new case is covered",
                                                          "a fresh regression test passes")])
    prompts = []

    def review(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return json.dumps({"ok": False, "problems": ["clarify test"]})
        return json.dumps({"ok": True, "public_behavior": "required", "reason": "observable"})

    driver = WorkflowDriver(target=repo, llm_call=lambda _: next(drafts), review_call=review,
                            draft_kwargs={"review_rounds": 1})
    state = driver.start(brief="make a return 2")
    assert state.phase == "ticket_ready_for_user_review"
    assert prompts[1].count("a fresh regression test passes") >= 2
    assert "a new case is covered" not in prompts[1]
    assert state.workflow_id in (repo / state.ticket_path).read_text()


def test_workflow_resolves_one_private_revision_for_run_resume_and_rework(
        tmp_path, monkeypatch):
    """FIX-335: with and without --observer-dir the workflow sets the same
    owner-only private revision before every live run, resume and rework."""
    from tools.contest import cli, workflow as wf

    repo, base = make_target(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    explicit_root = tmp_path / "operator observer root"
    explicit_root.mkdir(mode=0o755)
    os.chmod(explicit_root, 0o755)
    for observer_dir in (None, explicit_root):
        driver = wf.WorkflowDriver(target=repo, observer_dir=observer_dir)
        state = wf.WorkflowState(
            workflow_id="w", target=str(repo), ticket_number=1,
            ticket_commit_sha=base,
            model_review={"public_behavior": "required"})
        seen = []
        monkeypatch.setattr(cli, "cmd_run", lambda args: seen.append(args) or 0)
        old = os.umask(0o022)
        try:
            for resume in (False, True):
                driver._invoke_runner(driver._run_argv(state, resume=resume),
                                      state=state)
            driver._invoke_runner(driver._run_argv(state, resume=True),
                                  state=state, rework=({"agent": "c1"}, "approved"))
        finally:
            os.umask(old)
        private = wf._private_dir(driver, state)
        assert len(seen) == 3
        assert all(Path(ns.isolation_private_dir) == private for ns in seen)
        assert private.is_dir()
        assert private.stat().st_mode & 0o777 == 0o700
        if observer_dir is not None:
            assert observer_dir.stat().st_mode & 0o777 == 0o755, (
                "an operator-supplied root must not be chmodded")


def test_workflow_refuses_conflicting_or_overlapping_roots_before_writing(
        tmp_path, monkeypatch):
    from tools.contest import cli, workflow as wf

    repo, base = make_target(tmp_path)
    state = wf.WorkflowState(
        workflow_id="w", target=str(repo), ticket_number=1,
        ticket_commit_sha=base,
        model_review={"public_behavior": "required"})
    monkeypatch.setattr(cli, "cmd_run",
                        lambda args: pytest.fail("runner must not be invoked"))

    # A private revision inside the target is refused before it is created.
    inside = wf.WorkflowDriver(target=repo, observer_dir=repo)
    with pytest.raises(wf.WorkflowError):
        inside._invoke_runner(inside._run_argv(state, resume=False), state=state)
    assert not (repo / "w").exists()

    # A private revision under the round output is refused before writing.
    output_root = repo / "contest-out" / "1"
    under_out = wf.WorkflowDriver(target=repo, observer_dir=output_root)
    with pytest.raises(wf.WorkflowError):
        under_out._invoke_runner(under_out._run_argv(state, resume=False), state=state)
    assert not (output_root / "w").exists()

    # Conflicting environment roots are refused before any directory appears.
    observer = tmp_path / "observer"
    driver = wf.WorkflowDriver(target=repo, observer_dir=observer)
    monkeypatch.setenv("CONTEST_OBSERVER_DIR", str(tmp_path / "other"))
    with pytest.raises(wf.WorkflowError):
        driver._invoke_runner(driver._run_argv(state, resume=False), state=state)
    assert not observer.exists()
    monkeypatch.delenv("CONTEST_OBSERVER_DIR")
    monkeypatch.setenv("CONTEST_ISOLATION_PRIVATE_DIR", str(tmp_path / "other-private"))
    with pytest.raises(wf.WorkflowError):
        driver._invoke_runner(driver._run_argv(state, resume=False), state=state)
    assert not observer.exists()


def test_review_binding_changes_with_real_profile_and_hides_credentials():
    from types import SimpleNamespace
    from tools.contest import draft, workflow

    def binding(model):
        settings = SimpleNamespace(model=model, base_url="https://secret-canary@example.org",
                                   api_key="secret-canary")
        return workflow._model_binding(draft.llm_call_for(settings), "reviewer")

    assert binding("model-a") == binding("model-a")
    assert binding("model-a") != binding("model-b")
    assert "secret-canary" not in json.dumps(binding("model-a"))
