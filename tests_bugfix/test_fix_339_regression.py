"""Offline regression guards for FIX-339: plan evidence validation and handoff."""

from __future__ import annotations

import json
import shlex
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.contest import export, gates, plan_input, workspace, workflow
from tools.contest.plan_input import Gate1Outcome, PlanTaskResult


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                          check=True, text=True).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / ".agent").mkdir(parents=True)
    (root / "epic-tasks").mkdir(parents=True)
    (root / "pkg" / "a.py").write_text("def a():\n    return 1\n")
    (root / "secret.py").write_text("SECRET = 'do not leak'\n")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    (root / "link.py").symlink_to("secret.py")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial")
    return root


def _task(task_id="AUTO-T1", *, file="pkg/a.py", deps=None, extra=None) -> dict:
    task = {
        "id": task_id, "title": "t", "instruction": "i",
        "target_files": [file], "acceptance_check": "true",
        "status": "todo", "round": 0, "attempt": 0, "impl_version": 1,
        "cited_locations": [{"file": file}], "dependencies": list(deps or []),
    }
    if extra:
        task.update(extra)
    return task


def _plan(repo: Path, tasks, *, marker="complete") -> Path:
    plan = repo / ".agent" / "plan.json"
    plan.write_text(json.dumps({
        "goal": "g", "base_dir": str(repo.resolve()),
        "created_at": "t0", "tasks": tasks,
    }))
    (repo / ".agent" / "plan.emitted").write_text(marker + "\n")
    return plan


def _ok(calls):
    def verify(candidate, base_dir, config):
        calls.append((candidate, base_dir))
        return Gate1Outcome(accepted=True, stage="presence",
                            reason="presence check passed")
    return verify


def _prepared(repo, tasks, task_id="AUTO-T1", verify=None):
    plan = _plan(repo, tasks)
    calls: list = []
    result = plan_input.prepare_plan_task(
        repo, "HEAD", plan, task_id, verify=verify or _ok(calls))
    return result, calls, plan


def test_symlink_citation_is_never_read_and_export_excludes_links(tmp_path):
    repo = _repo(tmp_path)
    result, calls, _ = _prepared(repo, [_task(file="link.py")])
    assert result.ok
    evidence = result.evidence
    assert evidence.excerpts[0].text == ""
    assert evidence.excerpts[0].blob_id == ""
    assert "SECRET" not in json.dumps(evidence.to_dict())
    export_dir = calls[0][1]
    assert not (Path(export_dir) / "link.py").exists()
    assert not (Path(export_dir) / "link.py").is_symlink()


def test_plan_input_reads_regular_blobs_ignored_by_git_archive(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".gitattributes").write_text("pkg/a.py export-ignore\n")
    _git(repo, "add", ".gitattributes")
    _git(repo, "commit", "-q", "-m", "ignore source in archives")
    result, _calls, _ = _prepared(
        repo, [_task(file="pkg/a.py", extra={"cited_locations": [
            {"file": "pkg/a.py", "line_start": 1, "line_end": 2}]})])
    assert result.ok
    excerpt = result.evidence.excerpts[0]
    expected = _git(repo, "rev-parse", "HEAD:pkg/a.py")
    assert excerpt.blob_id == expected
    assert excerpt.text == "def a():\n    return 1"
    assert (excerpt.line_start, excerpt.line_end) == (1, 2)


def test_every_citation_range_for_a_file_is_kept(tmp_path):
    repo = _repo(tmp_path)
    (repo / "pkg" / "a.py").write_text("".join(f"L{n}\n" for n in range(1, 21)))
    _git(repo, "add", "pkg/a.py")
    _git(repo, "commit", "-q", "-m", "number source lines")
    result, _calls, _ = _prepared(repo, [_task(extra={"cited_locations": [
        {"file": "pkg/a.py", "line_start": 2, "line_end": 2},
        {"file": "pkg/a.py", "line_start": 15, "line_end": 15},
    ]})])
    assert result.ok
    assert [excerpt.text for excerpt in result.evidence.excerpts] == ["L2", "L15"]
    assert len(result.evidence.blob_ids) == 1


def test_plan_reads_original_commit_even_with_git_replace_ref(tmp_path):
    repo = _repo(tmp_path)
    original = _git(repo, "rev-parse", "HEAD")
    (repo / "pkg" / "a.py").write_text("def a():\n    return 2\n")
    _git(repo, "add", "pkg/a.py")
    _git(repo, "commit", "-q", "-m", "replacement commit")
    replacement = _git(repo, "rev-parse", "HEAD")
    _git(repo, "replace", original, replacement)

    plan = _plan(repo, [_task(extra={"cited_locations": [
        {"file": "pkg/a.py", "line_start": 1, "line_end": 2}]})])
    result = plan_input.prepare_plan_task(repo, original, plan, "AUTO-T1",
                                          verify=_ok([]))
    assert result.ok
    assert result.evidence.source_sha == original
    assert result.evidence.excerpts[0].text == "def a():\n    return 1"


def test_out_of_range_citation_is_explicit_absence_not_reversed(tmp_path):
    repo = _repo(tmp_path)
    result, _calls, _ = _prepared(
        repo, [_task(file="pkg/a.py", extra={"cited_locations": [
            {"file": "pkg/a.py", "line_start": 50, "line_end": 60}]})])
    assert result.ok
    excerpt = result.evidence.excerpts[0]
    assert excerpt.text == ""
    assert excerpt.line_start == 0 and excerpt.line_end == 0


@pytest.mark.parametrize("loc", [
    {"file": "pkg/a.py", "line_start": 5, "line_end": 2},
    {"file": "pkg/a.py", "line_start": 0, "line_end": 2},
    {"file": "pkg/a.py", "line_start": "1", "line_end": 2},
])
def test_invalid_line_range_refused(tmp_path, loc):
    repo = _repo(tmp_path)
    result, _calls, _ = _prepared(
        repo, [_task(extra={"cited_locations": [loc]})])
    assert not result.ok
    assert result.refusal.kind == "malformed_plan"


@pytest.mark.parametrize("deps", [
    {"AUTO-T2": True}, "AUTO-T2", 3, ["AUTO-T1"], ["AUTO-T2", "AUTO-T2"],
    [""], [{"id": "AUTO-T2"}],
])
def test_malformed_dependencies_refused_without_type_error(tmp_path, deps):
    repo = _repo(tmp_path)
    task = _task()
    task["dependencies"] = deps
    result, _calls, plan = _prepared(repo, [task])
    assert not result.ok
    assert result.refusal.kind == "malformed_plan"
    assert plan_input.list_eligible_tasks(repo, plan, "HEAD") == []


def test_invalid_utf8_plan_is_refused_without_exception(tmp_path):
    repo = _repo(tmp_path)
    plan = _plan(repo, [_task()])
    plan.write_bytes(b"\xff\xfe")
    result = plan_input.prepare_plan_task(repo, "HEAD", plan, "AUTO-T1",
                                          verify=_ok([]))
    assert not result.ok
    assert result.refusal.kind == "malformed_plan"
    assert plan_input.list_eligible_tasks(repo, plan, "HEAD") == []


def test_plan_check_reports_invalid_utf8_as_cli_error(tmp_path, capsys):
    from tools.contest import cli as contest_cli

    repo = _repo(tmp_path)
    plan = repo / ".agent" / "plan.json"
    plan.write_bytes(b"\xff\xfe")
    args = SimpleNamespace(cmd="plan-check", target=str(repo), task=None,
                           plan=None, config=None, base="HEAD")
    assert contest_cli.cmd_plan_check(args) == contest_cli.EXIT_FAILED
    assert "cannot read" in capsys.readouterr().err


def test_dependency_cycle_and_self_dependency_refused(tmp_path):
    repo = _repo(tmp_path)
    cycle = [_task("AUTO-T1", deps=["AUTO-T2"]),
             _task("AUTO-T2", deps=["AUTO-T1"])]
    result, _calls, plan = _prepared(repo, cycle)
    assert not result.ok
    assert "cycle" in result.refusal.reason
    assert plan_input.list_eligible_tasks(repo, plan, "HEAD") == []
    self_dep = [_task("AUTO-T1", deps=["AUTO-T1"])]
    result2, _calls2, _ = _prepared(repo, self_dep)
    assert not result2.ok
    assert result2.refusal.kind == "malformed_plan"


def test_conversion_exception_is_structured_refusal_and_cleans_export(
        tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    created: list = []

    def fake_export(repo_path, sha):
        tmp = Path(tempfile.mkdtemp(prefix="plan-input-export-"))
        created.append(tmp)
        return tmp

    monkeypatch.setattr(plan_input, "_export_commit", fake_export)
    monkeypatch.setattr(plan_input, "_task_to_candidate",
                        lambda task: (_ for _ in ()).throw(ValueError("bad task")))
    plan = _plan(repo, [_task()])
    result = plan_input.prepare_plan_task(
        repo, "HEAD", plan, "AUTO-T1", verify=_ok([]))
    assert not result.ok
    assert result.refusal.kind == "malformed_plan"
    assert created and not created[0].exists()


def test_export_cleaned_on_success_and_refusal_but_not_caller_dir(
        tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    created: list = []

    def fake_export(repo_path, sha):
        tmp = Path(tempfile.mkdtemp(prefix="plan-input-export-"))
        created.append(tmp)
        return tmp

    monkeypatch.setattr(plan_input, "_export_commit", fake_export)
    plan = _plan(repo, [_task()])
    ok = plan_input.prepare_plan_task(
        repo, "HEAD", plan, "AUTO-T1", verify=_ok([]))
    assert ok.ok and not created[-1].exists()
    caller = repo / "caller-export"
    caller.mkdir()
    monkeypatch.setattr(plan_input, "_export_commit", lambda r, s: caller)
    ok2 = plan_input.prepare_plan_task(
        repo, "HEAD", plan, "AUTO-T1", verify=_ok([]))
    assert ok2.ok and caller.is_dir()


def test_plan_mutated_by_verifier_is_refused_and_export_cleaned(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    plan = _plan(repo, [_task()])
    exported = Path(tempfile.mkdtemp(prefix=plan_input._EXPORT_PREFIX))

    def mutate_then_accept(candidate, base_dir, config):
        plan.write_bytes(plan.read_bytes() + b" ")
        return Gate1Outcome(accepted=True, stage="presence",
                            reason="presence check passed")

    monkeypatch.setattr(plan_input, "_export_commit", lambda repo_path, sha: exported)
    result = plan_input.prepare_plan_task(
        repo, "HEAD", plan, "AUTO-T1", verify=mutate_then_accept)
    assert not result.ok
    assert result.refusal.kind == "snapshot_changed"
    assert not exported.exists()


def test_fresh_matching_collect_is_copied_into_gate_export(tmp_path, monkeypatch):
    from tools.auto import collect_bridge, gate1_filter
    from tools.collect import cli as collect_cli

    repo = _repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD")
    source = repo / ".collect"
    source.mkdir()
    (source / "artifact.json").write_text('{"modules": []}')
    (source / "collect_manifest.json").write_text(json.dumps({
        "git_sha": sha, "dirty": False,
    }))
    observed = []

    monkeypatch.setattr(collect_cli, "resolve_collect_dir",
                        lambda root, config: Path(root) / ".collect")

    def bridge(root, config, **kwargs):
        present = (Path(root) / ".collect" / "artifact.json").is_file()
        observed.append(present)
        return SimpleNamespace(usable=present, status="fresh" if present else "absent")

    def gate(candidates, base_dir, config, *, collect_bridge=None, counters=None, **kwargs):
        return (list(candidates) if collect_bridge and collect_bridge.usable else [], [])

    monkeypatch.setattr(collect_bridge, "make_collect_bridge", bridge)
    monkeypatch.setattr(gate1_filter, "filter_candidates", gate)
    plan = _plan(repo, [_task()])
    result = plan_input.prepare_plan_task(repo, "HEAD", plan, "AUTO-T1")
    assert result.ok
    assert observed == [True]
    assert result.evidence.collect_fresh


def test_run_tests_detail_preserves_not_applicable_for_empty_selection():
    profile = SimpleNamespace(roots=lambda: ("tests",))
    summary, tail = gates.run_tests_detail(
        Path.cwd(), profile=profile, files=[])
    assert summary == "NOT APPLICABLE"
    assert "PASS" not in summary and "FAIL" not in summary
    assert tail


def test_allocate_number_repeat_relative_and_absolute_after_restart(tmp_path):
    target = tmp_path / "repo"
    (target / "epic-tasks").mkdir(parents=True)
    ticket = target / "epic-tasks" / "01-wf-fixed.md"
    ticket.write_text("ticket\n")
    number, path = workflow.allocate_number(
        target, workflow_id="wf-fixed", ticket_path="epic-tasks/01-wf-fixed.md")
    assert number == 1
    again = workflow.allocate_number(
        target, workflow_id="wf-fixed", ticket_path=str(ticket))
    assert again == (number, path)
    # A journal written with an absolute path is accepted by a relative call.
    journal = target / "contest-out" / workflow.ALLOCATION_FILENAME
    data = json.loads(journal.read_text())
    data["reservations"][0]["ticket_path"] = str(ticket)
    journal.write_text(json.dumps(data))
    assert workflow.allocate_number(
        target, workflow_id="wf-fixed", ticket_path="epic-tasks/01-wf-fixed.md"
    ) == (number, path)


def test_allocate_number_rejects_outside_paths_and_other_owners(tmp_path):
    target = tmp_path / "repo"
    (target / "epic-tasks").mkdir(parents=True)
    outside = tmp_path / "01-outside.md"
    outside.write_text("x\n")
    with pytest.raises(workflow.WorkflowError, match="outside"):
        workflow.allocate_number(target, workflow_id="wf", ticket_path=str(outside))
    with pytest.raises(workflow.WorkflowError, match="outside"):
        workflow.allocate_number(target, workflow_id="wf",
                                 ticket_path="../01-outside.md")
    ticket = target / "epic-tasks" / "02-wf.md"
    ticket.write_text("x\n")
    workflow.allocate_number(target, workflow_id="wf", ticket_path="epic-tasks/02-wf.md")
    with pytest.raises(workflow.WorkflowError, match="reserved"):
        workflow.allocate_number(target, workflow_id="other",
                                 ticket_path="epic-tasks/02-wf.md")


def test_allocate_number_rejects_non_object_journal_entries(tmp_path):
    target = tmp_path / "repo"
    (target / "contest-out").mkdir(parents=True)
    journal = target / "contest-out" / workflow.ALLOCATION_FILENAME
    journal.write_text(json.dumps({
        "version": 1,
        "reservations": ["not a reservation object"],
    }))
    with pytest.raises(workflow.WorkflowError, match="reservation entry"):
        workflow.allocate_number(target, workflow_id="wf-fixed", number=7)


def test_failed_clone_before_origin_retries_safely(tmp_path, monkeypatch):
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    base = _git(repo, "rev-parse", "HEAD")
    rounds = tmp_path / "rounds"
    real_git = workspace._git
    attempts = {"n": 0}

    def flaky(root, args, *a, **k):
        if args and args[0] == "clone" and "--no-hardlinks" not in args:
            attempts["n"] += 1
            partial = Path(args[-1])
            partial.mkdir(parents=True, exist_ok=True)
            (partial / "junk").write_text("partial")
            raise workspace.WorkspaceError("simulated failure before origin")
        return real_git(root, args, *a, **k)

    monkeypatch.setattr(workspace, "_git", flaky)
    ws = workspace.reset_clone(repo, rounds, 7, "agent-a", base)
    assert attempts["n"] == 1
    assert ws.path.is_dir()
    assert _git(ws.path, "rev-parse", "HEAD") == base
    assert not any(p.name.startswith(".7-agent-a.clone-") for p in rounds.iterdir())


def test_reset_clone_refuses_and_preserves_preexisting_empty_directory(tmp_path):
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    rounds = tmp_path / "rounds"
    rounds.mkdir()
    existing = rounds / "42-agent-a"
    existing.mkdir()

    with pytest.raises(workspace.WorkspaceError, match="not a git clone"):
        workspace.reset_clone(repo, rounds, 42, "agent-a", base)
    assert existing.is_dir()
    assert list(existing.iterdir()) == []


def test_external_summary_claims_pinned_and_quoted_paths(tmp_path):
    repo = tmp_path / "repo with space"
    (repo / "epic-tasks").mkdir(parents=True)
    (repo / "epic-tasks" / "01-t.md").write_text("## Claims\n\n- [new] thing\n")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "ticket")
    base = _git(repo, "rev-parse", "HEAD")
    out = tmp_path / "round out"
    out.mkdir()
    wt = tmp_path / "work tree"
    wt.mkdir()
    state = SimpleNamespace(
        round_no=3, ticket="01-t.md", started_at=time.time(),
        agents=[], table_rows=lambda: [],
    )
    (out / "agent-a.patch").write_text("patch\n")
    target = export.write_summary(
        out, state, base, [(out / "agent-a.patch")], repo=repo,
        target=str(repo), profile=SimpleNamespace(), cross_out=out,
        tasks=repo / "epic-tasks")
    text = target.read_text()
    assert text.count("--claims") == 1
    judge_line = [line for line in text.splitlines() if "judge_epic_round.py" in line][0]
    parts = shlex.split(judge_line)
    assert "--claims" in parts
    # A dirty working-tree ticket change cannot add claims the pinned commit lacks.
    (repo / "epic-tasks" / "01-t.md").write_text("## Claims\n\n- [new] dirty\n")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "same")
    text2 = export.write_summary(
        out, state, base, [(out / "agent-a.patch")], repo=repo,
        target=str(repo), profile=SimpleNamespace(), cross_out=out,
        tasks=repo / "epic-tasks").read_text()
    assert text2.count("--claims") == 1


def test_external_summary_absolute_ticket_uses_pinned_claims(tmp_path):
    repo = tmp_path / "repo with space"
    (repo / "epic-tasks").mkdir(parents=True)
    ticket = repo / "epic-tasks" / "01-t.md"
    ticket.write_text("## Claims\n\n- [new] pinned claim\n")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pinned claims")
    base = _git(repo, "rev-parse", "HEAD")
    # The round can retain an absolute ticket spelling. The checkout can then
    # be edited after the pinned base; summary generation must use the pinned
    # ticket bytes rather than omit --claims based on that dirty file.
    ticket.write_text("# Dirty ticket with no Claims heading\n")
    out = tmp_path / "round out"
    out.mkdir()
    state = SimpleNamespace(round_no=3, ticket=str(ticket.resolve()),
                            started_at=time.time(), agents=[],
                            table_rows=lambda: [])
    commands = export._external_next_commands(
        out, state, base, [], repo, SimpleNamespace(), out, repo / "epic-tasks")
    assert "--claims" in shlex.split(commands[1])


def test_plan_check_guidance_states_dry_run_limits(tmp_path, capsys):
    from tools.contest import cli as contest_cli
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    args = SimpleNamespace(cmd="plan-check", target=str(repo), task=None,
                           plan=None, config=None, base="HEAD")
    assert contest_cli.cmd_plan_check(args) == 2
    err = capsys.readouterr().err
    assert "dry-run" in err.lower() and "call models" in err
    assert "does not execute tasks or commit" in err


def test_draft_and_run_resolve_same_external_status(tmp_path):
    from tools.contest import cli as contest_cli
    host = Path(__file__).resolve().parents[1]
    repo = tmp_path / "ext"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    args_host = SimpleNamespace(target=str(host))
    host_root, external = contest_cli._target_host_and_external(host, args_host)
    assert external is False and Path(host_root).resolve() == host.resolve()
    args_ext = SimpleNamespace(target=str(repo))
    host_root2, external2 = contest_cli._target_host_and_external(repo, args_ext)
    assert external2 is True
    # Both draft profile reads and run derive the same mode/hash for an
    # external target with real legacy defaults.
    from tools.contest.target_profile import load_target_profile
    first = load_target_profile(repo, "HEAD", host_repo=host_root2,
                                external=external2)
    second = load_target_profile(repo, "HEAD", host_repo=host_root2,
                                 external=external2)
    assert first.mode == second.mode == "LEGACY_DEFAULTS"
    assert first.sha256 == second.sha256
    # A host target with no profile is BUILTIN_DEFAULTS (never external), so
    # draft and run agree there too.
    hostlike = tmp_path / "host"
    hostlike.mkdir()
    _git(hostlike, "init", "-q")
    _git(hostlike, "config", "user.email", "t@example.com")
    _git(hostlike, "config", "user.name", "T")
    _git(hostlike, "commit", "-q", "--allow-empty", "-m", "init")
    builtin = load_target_profile(hostlike, "HEAD", host_repo=hostlike,
                                  external=False)
    assert builtin.mode == "BUILTIN_DEFAULTS"
    # A pinned JSON target is PROFILE with a stable hash across both reads.
    (repo / "contest-target.json").write_text(json.dumps({
        "version": 1,
        "test_roots": ["tests"],
        "cross_mode": "pytest",
        "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
        "selected_test_command": ["python3", "-m", "pytest", "{test_files}"],
    }))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "profile")
    args_ext2 = SimpleNamespace(target=str(repo))
    host_root3, external3 = contest_cli._target_host_and_external(repo, args_ext2)
    assert external3 is True
    pinned_first = load_target_profile(repo, "HEAD", host_repo=host_root3,
                                       external=external3)
    pinned_second = load_target_profile(repo, "HEAD", host_repo=host_root3,
                                        external=external3)
    assert pinned_first.mode == pinned_second.mode == "PROFILE"
    assert pinned_first.sha256 == pinned_second.sha256
