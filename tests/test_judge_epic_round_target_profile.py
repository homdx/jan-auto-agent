"""tests/test_judge_epic_round_target_profile.py — WORKFLOW-1: the portable judge.

`--state`/`--target` read the round identity from the state, verify each
workspace against the target and the recorded commit, materialize the commit
(dirty files cannot change a pinned result), and run the cross phase with the
target's profile roots. Older states need an explicit target and derive a
visibly unpinned legacy identity. The external SUMMARY commands point the judge
at the state/target/tasks and the real cross-out.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.contest.export import write_summary  # noqa: E402
from tools.contest.runner import AgentRun, AgentSpec, RoundState  # noqa: E402
from tools.contest.target_profile import (  # noqa: E402
    TargetProfile,
    load_target_profile,
)
from tools.contest.workspace import Workspace  # noqa: E402

PROFILE = {
    "version": 1,
    "test_roots": ["tests"],
    "cross_mode": "pytest",
    "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
    "selected_test_command": ["python3", "-m", "pytest", "{test_files}"],
}
TICKET = "# 1 — x\n\n**File:** `tools/auto/probe.py`\n\n**Also touches:** `tests/test_new.py`\n"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} in {cwd} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _target(tmp_path: Path, profile: dict | None, files: dict[str, str],
            name: str = "target") -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "wf1@example.com")
    _git(repo, "config", "user.name", "WF1")
    for relative, text in files.items():
        _write(repo, relative, text)
    (repo / "epic-tasks").mkdir()
    (repo / "epic-tasks" / "01-x.md").write_text(TICKET, encoding="utf-8")
    if profile is not None:
        (repo / "contest-target.json").write_text(json.dumps(profile), encoding="utf-8")
    base = _commit(repo, "base")
    return repo, base


def _agent(repo: Path, base: str, tmp_path: Path, name: str,
           changes: dict[str, str]) -> tuple[Workspace, str]:
    wt = tmp_path / f"wt-{name}"
    _git(repo, "worktree", "add", "-q", "-b", f"contest/1/{name}", str(wt), base)
    _git(wt, "config", "user.email", "wf1@example.com")
    _git(wt, "config", "user.name", "WF1")
    for relative, text in changes.items():
        _write(wt, relative, text)
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", f"change {name}")
    return Workspace(agent=name, path=wt, branch=f"contest/1/{name}",
                     base_sha=base, kind="worktree"), _git(wt, "rev-parse", "HEAD")


def _state(repo: Path, base: str, entries, *, profile: TargetProfile | None = None,
           round_no: int = 1, ticket: str = "01-x.md") -> RoundState:
    agents = []
    for name, ws, commit in entries:
        agents.append(AgentRun(
            agent=AgentSpec(name=name, provider_id="p", model_id="m"),
            workspace=ws, commit=commit))
    return RoundState(round_no=round_no, ticket=ticket, base_sha=base, started_at=0.0,
                      agents=agents,
                      target_path=str(repo),
                      profile_path=profile.path if profile else None,
                      profile_sha256=profile.sha256 if profile else None,
                      profile_mode=profile.mode if profile else None)


def _write_state(out: Path, state: RoundState) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    path = out / "state.json"
    path.write_text(json.dumps(state.to_dict(), indent=1), encoding="utf-8")
    return path


def _run_judge(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "judge_epic_round.py"), *args],
        capture_output=True, text=True, cwd=str(REPO_ROOT), timeout=300)


def _good_files() -> dict[str, str]:
    return {
        "tools/auto/probe.py": "VALUE = 0\n",
        "tests/test_base.py": "def test_base():\n    assert True\n",
    }


# ── --state pins the commit and refuses a changed HEAD ──────────────────────


def test_judge_state_scores_the_commit_and_ignores_dirty_files(tmp_path):
    repo, base = _target(tmp_path, PROFILE, _good_files())
    ws, commit = _agent(repo, base, tmp_path, "a", {
        "tests/test_new.py": "def test_new():\n    assert 2 + 2 == 4\n",
        "tools/auto/probe.py": "VALUE = 1\n",
    })
    # A dirty, failing test in the worktree: the judge scores the commit, not it.
    _write(ws.path, "tests/test_dirty.py", "def test_dirty():\n    assert False\n")
    state = _state(repo, base, [("a", ws, commit)], profile=load_target_profile(repo, base, external=True))
    state_path = _write_state(tmp_path / "out", state)

    proc = _run_judge("--round", "1", "--state", str(state_path),
                      "--target", str(repo), "--tasks", str(repo / "epic-tasks"),
                      "--tests")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "a" in proc.stdout
    assert "test_dirty" not in proc.stdout
    assert "PASS" in proc.stdout


def test_judge_state_refuses_a_changed_head(tmp_path):
    repo, base = _target(tmp_path, PROFILE, _good_files())
    ws, commit = _agent(repo, base, tmp_path, "a", {
        "tests/test_new.py": "def test_new():\n    assert True\n",
    })
    state = _state(repo, base, [("a", ws, commit)], profile=load_target_profile(repo, base, external=True))
    state_path = _write_state(tmp_path / "out", state)
    # Move the worktree past the recorded commit; the state must not score it.
    _write(ws.path, "tests/test_new.py", "def test_new():\n    assert False\n")
    _git(ws.path, "add", "-A")
    _git(ws.path, "commit", "-q", "-m", "moved past the state")

    proc = _run_judge("--round", "1", "--state", str(state_path),
                      "--target", str(repo), "--tasks", str(repo / "epic-tasks"))
    assert proc.returncode == 1
    assert "HEAD is" in proc.stderr or "refused" in proc.stderr


def test_judge_state_refuses_a_stale_profile_hash(tmp_path):
    repo, base = _target(tmp_path, PROFILE, _good_files())
    ws, commit = _agent(repo, base, tmp_path, "a", {"tests/test_new.py": "def test_x():\n    assert True\n"})
    state = _state(repo, base, [("a", ws, commit)], profile=load_target_profile(repo, base, external=True))
    data = json.loads(json.dumps(state.to_dict()))
    data["profile_sha256"] = "0" * 64
    state_path = tmp_path / "out" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(data), encoding="utf-8")

    proc = _run_judge("--round", "1", "--state", str(state_path),
                      "--target", str(repo), "--tasks", str(repo / "epic-tasks"))
    assert proc.returncode == 1
    assert "profile" in proc.stderr.lower()


def test_judge_state_refuses_a_wrong_base_override(tmp_path):
    repo, base = _target(tmp_path, PROFILE, _good_files())
    ws, commit = _agent(repo, base, tmp_path, "a", {"tests/test_new.py": "def test_x():\n    assert True\n"})
    state = _state(repo, base, [("a", ws, commit)], profile=load_target_profile(repo, base, external=True))
    state_path = _write_state(tmp_path / "out", state)
    proc = _run_judge("--round", "1", "--state", str(state_path),
                      "--target", str(repo), "--tasks", str(repo / "epic-tasks"),
                      "--base", "no-such-base")
    assert proc.returncode == 1
    assert "disagrees" in proc.stderr or "unreadable" in proc.stderr


# ── workspace verification: linked worktrees, clones, wrong origins ─────────


def test_judge_state_accepts_a_linked_worktree_sharing_the_common_dir(tmp_path):
    repo, base = _target(tmp_path, PROFILE, _good_files())
    ws, commit = _agent(repo, base, tmp_path, "a", {"tests/test_new.py": "def test_x():\n    assert True\n"})
    state = _state(repo, base, [("a", ws, commit)], profile=load_target_profile(repo, base, external=True))
    state_path = _write_state(tmp_path / "out", state)
    proc = _run_judge("--round", "1", "--state", str(state_path),
                      "--target", str(repo), "--tasks", str(repo / "epic-tasks"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "refused" not in proc.stderr


def test_judge_state_accepts_a_clone_with_the_target_origin(tmp_path):
    repo, base = _target(tmp_path, PROFILE, _good_files())
    ws, commit = _agent(repo, base, tmp_path, "a", {"tests/test_new.py": "def test_x():\n    assert True\n"})
    # Turn the worktree into a clone of the target with the same commit.
    clone = tmp_path / "clone-a"
    _git(repo, "clone", "-q", str(repo), str(clone))
    _git(clone, "checkout", "-q", "-B", "contest/1/a", commit)
    ws_clone = Workspace(agent="a", path=clone, branch="contest/1/a",
                         base_sha=base, kind="clone")
    state = _state(repo, base, [("a", ws_clone, commit)],
                   profile=load_target_profile(repo, base, external=True))
    state_path = _write_state(tmp_path / "out", state)
    proc = _run_judge("--round", "1", "--state", str(state_path),
                      "--target", str(repo), "--tasks", str(repo / "epic-tasks"))
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_judge_state_refuses_a_clone_with_the_wrong_origin(tmp_path):
    repo, base = _target(tmp_path, PROFILE, _good_files())
    ws, commit = _agent(repo, base, tmp_path, "a", {"tests/test_new.py": "def test_x():\n    assert True\n"})
    clone = tmp_path / "clone-a"
    _git(repo, "clone", "-q", str(repo), str(clone))
    _git(clone, "checkout", "-q", "-B", "contest/1/a", commit)
    other = tmp_path / "other.git"
    _git(tmp_path, "init", "-q", "--bare", str(other))
    _git(clone, "remote", "set-url", "origin", str(other))
    ws_clone = Workspace(agent="a", path=clone, branch="contest/1/a",
                         base_sha=base, kind="clone")
    state = _state(repo, base, [("a", ws_clone, commit)],
                   profile=load_target_profile(repo, base, external=True))
    state_path = _write_state(tmp_path / "out", state)
    proc = _run_judge("--round", "1", "--state", str(state_path),
                      "--target", str(repo), "--tasks", str(repo / "epic-tasks"))
    assert proc.returncode == 1
    assert "origin" in proc.stderr


def test_judge_state_refuses_a_worktree_with_a_foreign_common_dir(tmp_path):
    repo, base = _target(tmp_path, PROFILE, _good_files())
    ws, commit = _agent(repo, base, tmp_path, "a", {"tests/test_new.py": "def test_x():\n    assert True\n"})
    # A worktree of a different clone of the target: same commit, but its own
    # common directory, so it is not a linked worktree of the target.
    other = tmp_path / "other"
    _git(repo, "clone", "-q", str(repo), str(other))
    foreign = tmp_path / "foreign-wt"
    _git(other, "worktree", "add", "-q", "-b", "contest/1/a", str(foreign), commit)
    ws_foreign = Workspace(agent="a", path=foreign, branch="contest/1/a",
                           base_sha=base, kind="worktree")
    state = _state(repo, base, [("a", ws_foreign, commit)],
                   profile=load_target_profile(repo, base, external=True))
    state_path = _write_state(tmp_path / "out", state)
    proc = _run_judge("--round", "1", "--state", str(state_path),
                      "--target", str(repo), "--tasks", str(repo / "epic-tasks"))
    assert proc.returncode == 1
    assert "common directory" in proc.stderr


# ── older states: explicit target, derived or unpinned legacy ───────────────


def test_judge_older_state_needs_a_target_and_derives_the_profile(tmp_path):
    repo, base = _target(tmp_path, PROFILE, _good_files())
    ws, commit = _agent(repo, base, tmp_path, "a", {"tests/test_new.py": "def test_x():\n    assert True\n"})
    state = _state(repo, base, [("a", ws, commit)], profile=None)
    data = json.loads(json.dumps(state.to_dict()))
    for key in ("target_path", "profile_path", "profile_sha256", "profile_mode"):
        data.pop(key, None)
    state_path = tmp_path / "out" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(data), encoding="utf-8")

    # No target: a named refusal, never a host fallback.
    proc = _run_judge("--round", "1", "--state", str(state_path),
                      "--tasks", str(repo / "epic-tasks"))
    assert proc.returncode == 1
    assert "--target" in proc.stderr

    # With the target: the profile is derived from the target/base and the round scores.
    proc = _run_judge("--round", "1", "--state", str(state_path),
                      "--target", str(repo), "--tasks", str(repo / "epic-tasks"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "derived" in proc.stderr or "profile" in proc.stderr


def test_judge_older_state_with_no_profile_is_unpinned_legacy(tmp_path):
    repo, base = _target(tmp_path, None, _good_files())
    ws, commit = _agent(repo, base, tmp_path, "a", {"tests/test_new.py": "def test_x():\n    assert True\n"})
    state = _state(repo, base, [("a", ws, commit)], profile=None)
    data = json.loads(json.dumps(state.to_dict()))
    for key in ("target_path", "profile_path", "profile_sha256", "profile_mode"):
        data.pop(key, None)
    state_path = tmp_path / "out" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(data), encoding="utf-8")
    proc = _run_judge("--round", "1", "--state", str(state_path),
                      "--target", str(repo), "--tasks", str(repo / "epic-tasks"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNPINNED LEGACY" in proc.stderr


# ── cross with the profile roots ────────────────────────────────────────────


def test_cross_uses_the_configured_roots_and_reports_nothing_crossed_for_them(tmp_path):
    from scripts.judge_epic_round import cross_tests

    repo, base = _target(tmp_path, PROFILE, _good_files())
    provider_ws, _ = _agent(repo, base, tmp_path, "p", {
        "tests/test_new.py": "def test_new():\n    assert True\n",
        "tools/outside.txt": "x",
    })
    impl_ws, _ = _agent(repo, base, tmp_path, "i", {
        "tests/test_impl.py": "def test_impl():\n    assert True\n",
    })
    profile = load_target_profile(repo, base, external=True)
    out = tmp_path / "cross"
    data = cross_tests([("p", str(provider_ws.path)), ("i", str(impl_ws.path))], base,
                       profile=profile, out_dir=str(out), round_no=1, ticket="01-x.md")
    assert data["nothing_crossed"] is False
    assert "outside.txt" not in json.dumps(data)
    assert (out / "cross.json").is_file()


def test_cross_nothing_crossed_names_the_profile_roots(tmp_path):
    from scripts.judge_epic_round import cross_tests

    repo, base = _target(tmp_path, PROFILE, _good_files())
    impl_ws, _ = _agent(repo, base, tmp_path, "i", {"tools/auto/probe.py": "VALUE = 1\n"})
    profile = load_target_profile(repo, base, external=True)
    data = cross_tests([("i", str(impl_ws.path))], base, profile=profile,
                       out_dir=str(tmp_path / "cross"), round_no=1, ticket="01-x.md")
    assert data["nothing_crossed"] is True
    assert "tests" in data["note"]


# ── external SUMMARY commands ───────────────────────────────────────────────


def test_external_summary_commands_point_at_state_target_tasks_and_cross_out(tmp_path):
    repo, base = _target(tmp_path, PROFILE, _good_files())
    ws, commit = _agent(repo, base, tmp_path, "a", {"tests/test_new.py": "def test_x():\n    assert True\n"})
    profile = load_target_profile(repo, base, external=True)
    state = _state(repo, base, [("a", ws, commit)], profile=profile)
    out = tmp_path / "out dir" / "round 1"  # a path with spaces
    out.mkdir(parents=True)
    (out / "state.json").write_text(json.dumps(state.to_dict()), encoding="utf-8")
    (out / "entrants.json").write_text("{}", encoding="utf-8")

    target = write_summary(out, state, base, [str(out / "a.patch")], repo=repo,
                          profile=profile, cross_out=out, tasks=repo / "epic-tasks")
    text = target.read_text(encoding="utf-8")
    assert "--state" in text and str((out / "state.json").resolve()) in text
    assert "--target" in text and str(repo.resolve()) in text
    assert "--tasks" in text and str((repo / "epic-tasks").resolve()) in text
    assert "--cross-out" in text and str(out.resolve()) in text
    assert f"--worktree a={ws.path}" in text
    assert "setup_worktrees.py" in text and "--repo" in text
    # Absolute host scripts and shell-quoted argv (the path with spaces is quoted).
    assert str(REPO_ROOT / "scripts" / "judge_epic_round.py") in text
    assert "'" in text or '"' in text  # at least one shell-quoted argument


def test_host_summary_keeps_the_old_two_commands(tmp_path):
    # A host round (no target/profile) keeps the relative, old-style commands.
    repo, base = _target(tmp_path, PROFILE, _good_files(), name="host")
    ws, commit = _agent(repo, base, tmp_path, "a", {"tests/test_new.py": "def test_x():\n    assert True\n"})
    state = _state(repo, base, [("a", ws, commit)], profile=None)
    out = tmp_path / "out"
    out.mkdir()
    (out / "entrants.json").write_text("{}", encoding="utf-8")
    target = write_summary(out, state, base, [str(out / "a.patch")], repo=repo)
    text = target.read_text(encoding="utf-8")
    assert "judge_epic_round.py --round 1" in text
    assert "--state" not in text


def test_cmd_run_refuses_a_malformed_profile_before_any_work(tmp_path, capsys):
    from tools.contest import cli

    repo = tmp_path / "target with spaces"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "wf1@example.com")
    _git(repo, "config", "user.name", "WF1")
    for script in ("scripts/next_task.py", "scripts/append_task.py"):
        _write(repo, script, "# stub\n")
    _write(repo, "epic-tasks/01-x.md",
           "# 01 — x\n\n**Status:** open\n\n**File:** `tools/auto/probe.py`\n\n"
           "**Symbol:** `probe`\n")
    _write(repo, "contest-target.json", "{not json")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    code = cli.main(["run", "--ticket", "1", "--target", str(repo), "--dry-run",
                     "--no-tests", "--no-gate"])
    assert code == 1
    assert "profile refused" in capsys.readouterr().err
    assert not (repo / "contest-out").exists()


def test_cross_cell_with_no_selected_files_is_not_applicable(tmp_path):
    from scripts.judge_epic_round import _cross_cell

    repo, base = _target(tmp_path, PROFILE, _good_files())
    impl_ws, _ = _agent(repo, base, tmp_path, "i", {"tools/auto/probe.py": "VALUE = 1\n"})
    profile = load_target_profile(repo, base, external=True)
    cell = _cross_cell("p", str(impl_ws.path), [], "i", "HEAD", str(impl_ws.path),
                      60, 1, None, profile=profile)
    assert cell["passed"] is None and cell["total"] is None
    assert "NOT APPLICABLE" in cell["note"]


def test_external_summary_is_executable_and_round_bound(tmp_path):
    import shlex
    repo, base = _target(tmp_path, PROFILE, _good_files(), "repo with spaces")
    ws, commit = _agent(repo, base, tmp_path, "one", {"tests/test_x.py": "def test_x(): pass"})
    profile = load_target_profile(repo, base, external=True)
    state = _state(repo, base, [("one", ws, commit)], profile=profile)
    out = tmp_path / "round output"
    _write_state(out, state)
    summary = write_summary(out, state, base, ["one.patch"], repo=repo, profile=profile)
    command = next(line for line in summary.read_text().splitlines() if "judge_epic_round.py" in line)
    argv = shlex.split(command)
    proc = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, timeout=90)
    assert proc.returncode == 0, proc.stderr
    argv[argv.index("--round") + 1] = "2"
    assert subprocess.run(argv, cwd=tmp_path, timeout=90).returncode == 1


def test_cross_copy_rejects_destination_links_and_keeps_distinct_names(tmp_path):
    from scripts.judge_epic_round import _copy_tests
    repo, base = _target(tmp_path, PROFILE, _good_files())
    files = {"tests/a-b.py": "value = 1", "tests/a_b.py": "value = 2"}
    ws, _ = _agent(repo, base, tmp_path, "a", files)
    dest = tmp_path / "scratch"
    _write(ws.path, "tests/a-b.py", "dirty")
    copied = _copy_tests(ws.path, list(files), dest, "a", ("tests",), "pytest")
    assert len(set(copied)) == 2
    assert [(dest / name).read_text() for name in copied] == list(files.values())
    outside = tmp_path / "outside"
    outside.write_text("unchanged")
    (dest / "tests/a-b.py").symlink_to(outside)
    from tools.contest.target_profile import TargetConfigError
    with pytest.raises(TargetConfigError):
        _copy_tests(ws.path, list(files), dest, "a", ("tests",), "command")
    assert outside.read_text() == "unchanged"


def test_clone_only_commit_is_judged_from_git_and_cleanup_is_complete(tmp_path):
    repo, base = _target(tmp_path, PROFILE, _good_files())
    clone = tmp_path / "clone"
    _git(repo, "clone", "-q", str(repo), str(clone))
    _git(clone, "config", "user.email", "wf1@example.com")
    _git(clone, "config", "user.name", "WF1")
    _write(clone, "tests/test_clone.py", "def test_clone(): pass")
    commit = _commit(clone, "only in clone")
    assert subprocess.run(["git", "-C", str(repo), "cat-file", "-e", commit]).returncode != 0
    ws = Workspace("a", clone, "main", base, "clone")
    state = _state(repo, base, [("a", ws, commit)], profile=load_target_profile(repo, base))
    path = _write_state(tmp_path / "out", state)
    _write(clone, "tests/test_clone.py", "raise RuntimeError('dirty')")
    before = _git(clone, "worktree", "list")
    proc = _run_judge("--round", "1", "--state", str(path), "--tests")
    assert proc.returncode == 0 and "PASS" in proc.stdout, proc.stderr
    assert _git(clone, "worktree", "list") == before
