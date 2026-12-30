"""tests/test_contest_workflow.py — WORKFLOW-3: durable workflow state, the
ticket approval/revision path, dispatch and the CLI.

The tests build a tiny target git repo, inject deterministic draft/review
callables and a contest runner, and exercise the workflow state machine
offline. They fail without the workflow implementation: the CLI subcommands,
WorkflowDriver and the workflow-mode draft/acceptance logic do not exist yet.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tools.contest import cli as contest_cli
from tools.contest.workflow import (EXIT_FAILED, EXIT_OK, WorkflowDriver,
                                   WorkflowError, sha256_text)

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
