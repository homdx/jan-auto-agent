"""tests/test_contest_target_profile_harvest.py — WORKFLOW-1: harvest through a profile.

A target whose only test layout is `tests/` (or a command-mode root with
non-Python files, or a `.smoke_tests`-only root) is harvested with its own
contract, not jan-auto-agent's four Python roots. Every case builds temp repos
and worktrees; nothing calls a live provider.
"""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.contest.gates import judge_worktree  # noqa: E402
from tools.contest.harvest import harvest, rework_message  # noqa: E402
from tools.contest.runner import RoundState  # noqa: E402
from tools.contest.target_profile import (  # noqa: E402
    TargetProfile,
    TargetConfigError,
    load_target_profile,
)
from tools.contest.workspace import Workspace  # noqa: E402

_COLUMNS = ["ticket", "finding", "outcome", "commit", "note"]

_RUNNER = """\
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
if len(sys.argv) > 2:
    files = [pathlib.Path(a) for a in sys.argv[2:]]
else:
    files = sorted(root.rglob("*")) if root.is_dir() else []
failed = 0
for path in files:
    if not path.is_file():
        failed += 1
        print(f"MISSING {path}")
        continue
    try:
        exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), {"__name__": "__main__"})
    except BaseException as exc:  # noqa: BLE001 — a failing spec is a failing suite
        failed += 1
        print(f"FAILED {path}: {exc}")
sys.exit(1 if failed else 0)
"""

_PYTEST_DEFAULT = {
    "version": 1,
    "test_roots": ["tests"],
    "cross_mode": "pytest",
    "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
    "selected_test_command": ["python3", "-m", "pytest", "{test_files}"],
}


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


def _target(tmp_path: Path, profile: dict | None,
            files: dict[str, str] | None = None, *,
            name: str = "target") -> tuple[Path, str]:
    """A target repo at a base commit with *files* and the profile at that commit."""
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "wf1@example.com")
    _git(repo, "config", "user.name", "WF1")
    for relative, text in (files or {}).items():
        _write(repo, relative, text)
    if profile is not None:
        (repo / "contest-target.json").write_text(json.dumps(profile), encoding="utf-8")
    base = _commit(repo, "base")
    return repo, base


def _worktree(repo: Path, base: str, tmp_path: Path, agent: str = "a") -> Workspace:
    wt = tmp_path / f"wt-{agent}"
    _git(repo, "worktree", "add", "-q", "-b", f"contest/1/{agent}", str(wt), base)
    _git(wt, "config", "user.email", "wf1@example.com")
    _git(wt, "config", "user.name", "WF1")
    return Workspace(agent=agent, path=wt, branch=f"contest/1/{agent}",
                     base_sha=base, kind="worktree")


def _change(ws: Workspace, relative: str, text: str) -> str:
    _write(ws.path, relative, text)
    _git(ws.path, "add", "-A")
    _git(ws.path, "commit", "-q", "-m", f"change {relative}")
    return _git(ws.path, "rev-parse", "HEAD")


def _change_many(ws: Workspace, changes: dict[str, str]) -> str:
    for relative, text in changes.items():
        _write(ws.path, relative, text)
    _git(ws.path, "add", "-A")
    _git(ws.path, "commit", "-q", "-m", "change")
    return _git(ws.path, "rev-parse", "HEAD")


def _record(ws: Workspace, ticket: Path, commit: str) -> None:
    ws.progress_csv.parent.mkdir(parents=True, exist_ok=True)
    existed = ws.progress_csv.is_file() and ws.progress_csv.stat().st_size > 0
    with open(ws.progress_csv, "a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=_COLUMNS)
        if not existed:
            writer.writeheader()
        writer.writerow({"ticket": ticket.name, "finding": "", "outcome": "DONE",
                         "commit": commit, "note": ""})


def _ticket(tmp_path: Path, *declared: str) -> Path:
    ticket = tmp_path / "epic-tasks" / "01-x.md"
    ticket.parent.mkdir(parents=True, exist_ok=True)
    ticket.write_text(
        "# 1 — x\n\n**File:** "
        + "`, `".join(declared)
        + "\n", encoding="utf-8")
    return ticket


def _profile(tmp_path: Path, profile: dict, files: dict[str, str], *,
             name: str = "target") -> tuple[Path, str, Workspace, Path]:
    repo, base = _target(tmp_path, profile, files)
    ticket = _ticket(tmp_path, "tools/auto/probe.py", "tests/test_new.py")
    ws = _worktree(repo, base, tmp_path)
    return repo, base, ws, ticket


# ── a tests/-only fixture uses its own suite, not jan's roots ───────────────


def test_tests_only_fixture_is_harvested_with_its_own_root(tmp_path):
    profile = {**_PYTEST_DEFAULT, "test_roots": ["tests"]}
    files = {
        "tests/test_base.py": "def test_base():\n    assert True\n",
        "tools/auto/probe.py": "VALUE = 0\n",
    }
    repo, base, ws, ticket = _profile(tmp_path, profile, files)
    commit = _change(ws, "tests/test_new.py", "def test_new():\n    assert 2 + 2 == 4\n")
    _record(ws, ticket, commit)

    profile_loaded = load_target_profile(repo, base, external=True)
    assert profile_loaded.test_roots == ("tests",)
    h = harvest(ws, ticket, run_tests=True, budget_sec=120, profile=profile_loaded)
    assert h.verdict == "READY", [r.text for r in h.reasons if r.blocking]
    assert h.facts["test_files"] == 1
    assert "tests:PASS" in h.facts["tests_run"] or h.facts["tests_run"] == "PASS"


def test_profile_roots_replace_the_four_host_roots(tmp_path):
    # The candidate breaks a file under tests_bugfix/ that the host would run and
    # the profile does not: with the profile it is not a failure, and the scorecard
    # counts only the configured root.
    profile = {**_PYTEST_DEFAULT, "test_roots": ["tests"]}
    files = {
        "tests/test_base.py": "def test_base():\n    assert True\n",
        "tests_bugfix/test_old.py": "def test_old():\n    assert False\n",
        "tools/auto/probe.py": "VALUE = 0\n",
    }
    repo, base, ws, ticket = _profile(tmp_path, profile, files)
    commit = _change_many(ws, {"tests/test_new.py": "def test_new():\n    assert True\n",
                              "tools/auto/probe.py": "VALUE = 1\n"})
    _record(ws, ticket, commit)
    profile_loaded = load_target_profile(repo, base, external=True)
    h = harvest(ws, ticket, run_tests=True, budget_sec=120, profile=profile_loaded)
    assert h.verdict == "READY", [r.text for r in h.reasons if r.blocking]
    # Unprofiled, the same tree would run the four roots and fail on tests_bugfix.
    unprofiled = harvest(ws, ticket, run_tests=True, budget_sec=120)
    assert unprofiled.verdict == "REWORK"
    assert any(r.code == "tests_failed" for r in unprofiled.reasons)


def test_no_test_file_gate_names_the_configured_roots(tmp_path):
    profile = {**_PYTEST_DEFAULT, "test_roots": ["specs", "tests"]}
    files = {"tools/auto/probe.py": "VALUE = 0\n"}
    repo, base, ws, ticket = _profile(tmp_path, profile, files)
    commit = _change(ws, "tools/auto/probe.py", "VALUE = 1\n")
    _record(ws, ticket, commit)
    profile_loaded = load_target_profile(repo, base, external=True)
    h = harvest(ws, ticket, run_tests=True, budget_sec=60, profile=profile_loaded)
    reason = next(r for r in h.reasons if r.code == "no_test_file")
    assert "specs / tests" in reason.text
    assert "specs / tests" in rework_message(h, 1, 3, profile=profile_loaded)


def test_test_file_required_false_does_not_block_ready(tmp_path):
    profile = {**_PYTEST_DEFAULT, "test_roots": ["tests"], "test_file_required": False}
    files = {"tests/test_base.py": "def test_base():\n    assert True\n",
             "tools/auto/probe.py": "VALUE = 0\n"}
    repo, base, ws, ticket = _profile(tmp_path, profile, files)
    commit = _change(ws, "tools/auto/probe.py", "VALUE = 1\n")
    _record(ws, ticket, commit)
    profile_loaded = load_target_profile(repo, base, external=True)
    assert profile_loaded.test_file_required is False
    h = harvest(ws, ticket, run_tests=True, budget_sec=120, profile=profile_loaded)
    assert h.verdict == "READY", [r.text for r in h.reasons if r.blocking]
    assert "no_test_file" not in [r.code for r in h.reasons]


def test_omitted_test_file_required_defaults_true(tmp_path):
    profile = {k: v for k, v in _PYTEST_DEFAULT.items() if k != "test_file_required"}
    repo, base, ws, ticket = _profile(tmp_path, profile,
                                     {"tools/auto/probe.py": "VALUE = 0\n"})
    commit = _change(ws, "tools/auto/probe.py", "VALUE = 1\n")
    _record(ws, ticket, commit)
    profile_loaded = load_target_profile(repo, base, external=True)
    assert profile_loaded.test_file_required is True
    h = harvest(ws, ticket, run_tests=True, budget_sec=60, profile=profile_loaded)
    assert "no_test_file" in [r.code for r in h.reasons]


# ── command mode: a different root, non-.py files, original paths ───────────


def _command_profile() -> dict:
    return {
        "version": 1,
        "test_roots": ["spec"],
        "test_file_required": True,
        "cross_mode": "command",
        "full_test_command": ["python3", "run_specs.py", "{test_roots}"],
        "selected_test_command": ["python3", "run_specs.py", "{test_files}"],
    }


def test_command_mode_harvest_uses_the_configured_command_and_root(tmp_path):
    files = {
        "run_specs.py": _RUNNER,
        "spec/base.spec": "assert 1 + 1 == 2\n",
        "tools/auto/probe.py": "VALUE = 0\n",
    }
    repo, base, ws, ticket = _profile(tmp_path, _command_profile(), files, name="cmd")
    commit = _change(ws, "spec/extra.spec", "assert 2 * 3 == 6\n")
    _record(ws, ticket, commit)
    profile_loaded = load_target_profile(repo, base, external=True)
    assert profile_loaded.cross_mode == "command"
    assert profile_loaded.test_roots == ("spec",)
    h = harvest(ws, ticket, run_tests=True, budget_sec=120, profile=profile_loaded)
    assert h.verdict == "READY", [r.text for r in h.reasons if r.blocking]
    assert h.facts["test_files"] == 1  # the candidate's added spec, by root
    assert "PASS" in h.facts["tests_run"]


def test_command_mode_nonzero_is_tests_failed_not_pass(tmp_path):
    files = {
        "run_specs.py": _RUNNER,
        "spec/base.spec": "assert 1 + 1 == 2\n",
        "tools/auto/probe.py": "VALUE = 0\n",
    }
    repo, base, ws, ticket = _profile(tmp_path, _command_profile(), files, name="cmd2")
    commit = _change(ws, "spec/broken.spec", "assert 1 == 2\n")
    _record(ws, ticket, commit)
    profile_loaded = load_target_profile(repo, base, external=True)
    h = harvest(ws, ticket, run_tests=True, budget_sec=120, profile=profile_loaded)
    assert h.verdict == "REWORK"
    assert any(r.code == "tests_failed" for r in h.reasons)
    assert "FAIL" in h.facts["tests_run"]


def test_command_mode_timeout_is_tests_slow(tmp_path):
    files = {
        "run_specs.py": _RUNNER,
        "tools/auto/probe.py": "VALUE = 0\n",
    }
    repo, base, ws, ticket = _profile(tmp_path, _command_profile(), files, name="cmd3")
    commit = _change(ws, "spec/slow.spec", "import time; time.sleep(30)\n")
    _record(ws, ticket, commit)
    profile_loaded = load_target_profile(repo, base, external=True)
    h = harvest(ws, ticket, run_tests=True, budget_sec=1, profile=profile_loaded)
    assert h.verdict == "REWORK"
    assert any(r.code == "tests_slow" for r in h.reasons)
    assert "TIMEOUT" in h.facts["tests_run"]


def test_command_mode_missing_executable_is_tests_failed(tmp_path):
    profile = _command_profile()
    profile["full_test_command"] = ["/no/such/spec-runner", "{test_roots}"]
    files = {"spec/base.spec": "assert True\n", "tools/auto/probe.py": "VALUE = 0\n"}
    repo, base, ws, ticket = _profile(tmp_path, profile, files, name="cmd4")
    commit = _change_many(ws, {"spec/ok.spec": "assert True\n",
                              "tools/auto/probe.py": "VALUE = 1\n"})
    _record(ws, ticket, commit)
    profile_loaded = load_target_profile(repo, base, external=True)
    h = harvest(ws, ticket, run_tests=True, budget_sec=60, profile=profile_loaded)
    assert h.verdict == "REWORK"
    assert any(r.code == "tests_failed" for r in h.reasons)
    assert "SPAWN_ERROR" in h.facts["tests_run"]


def test_command_mode_without_selected_command_is_refused_before_harvest(tmp_path):
    profile = _command_profile()
    del profile["selected_test_command"]
    repo, base, _ws, _ticket = _profile(tmp_path, profile, {"spec/a.spec": "assert True\n"},
                                       name="cmd5")
    with pytest.raises(TargetConfigError):
        load_target_profile(repo, base, external=True)


def test_command_mode_cross_copies_the_authors_files_to_their_original_paths():
    """The cross cell for command mode copies, does not rename."""
    import shutil
    import tempfile
    from scripts.judge_epic_round import _cross_cell_profile
    from tools.contest.target_profile import load_target_profile

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        provider = tmp / "provider"
        provider.mkdir()
        (provider / "spec").mkdir()
        (provider / "spec" / "extra.spec").write_text("assert True\n", encoding="utf-8")
        _git(provider, "init", "-q")
        _git(provider, "config", "user.email", "wf1@example.com")
        _git(provider, "config", "user.name", "WF1")
        _commit(provider, "pin provider tests")
        impl = tmp / "impl"
        impl.mkdir()
        (impl / "spec").mkdir()
        (impl / "run_specs.py").write_text(_RUNNER, encoding="utf-8")
        (impl / "spec" / "base.spec").write_text("assert True\n", encoding="utf-8")
        _git(impl, "init", "-q")
        _git(impl, "config", "user.email", "wf1@example.com")
        _git(impl, "config", "user.name", "WF1")
        _git(impl, "add", "-A")
        _git(impl, "commit", "-qm", "base")
        profile = TargetProfile(
            version=1, test_roots=("spec",), cross_mode="command",
            full_test_command=("python3", "run_specs.py", "{test_roots}"),
            selected_test_command=("python3", "run_specs.py", "{test_files}"),
            target=str(impl))
        cell = _cross_cell_profile("p", str(provider), ["spec/extra.spec"], "i",
                                  "HEAD", str(impl), 60, None, profile)
        assert cell["passed"] == 1 and cell["total"] == 1, cell
        # The runner is given exactly the author's relative path and fails when it
        # is absent, so a pass proves the copy landed at the original path.
        shutil.rmtree(tmp, ignore_errors=True)


def test_json_profile_cross_pytest_uses_configured_remote_executor(tmp_path):
    import shlex

    from tools.auto.executor import ExecutionResult, RemotePytestHost
    from tools.contest.remote_pytest import RemotePytestSettings
    from scripts.judge_epic_round import _cross_cell_profile

    provider = tmp_path / "provider"
    provider.mkdir()
    (provider / "tests").mkdir()
    (provider / "tests" / "test_contract.py").write_text(
        "def test_contract():\n    assert True\n", encoding="utf-8")
    _git(provider, "init", "-q")
    _git(provider, "config", "user.email", "wf1@example.com")
    _git(provider, "config", "user.name", "WF1")
    _commit(provider, "provider test")

    impl = tmp_path / "impl"
    impl.mkdir()
    (impl / "tests").mkdir()
    (impl / "tests" / "test_base.py").write_text(
        "def test_base():\n    assert True\n", encoding="utf-8")
    _git(impl, "init", "-q")
    _git(impl, "config", "user.email", "wf1@example.com")
    _git(impl, "config", "user.name", "WF1")
    _commit(impl, "implementation base")
    impl_ref = _git(impl, "rev-parse", "HEAD")

    profile = TargetProfile(
        version=1, test_roots=("tests",), cross_mode="pytest",
        full_test_command=("python3", "-m", "pytest", "{test_roots}"),
        selected_test_command=("python3", "-m", "pytest", "{test_files}"),
        target=str(impl))
    settings = RemotePytestSettings(
        enabled=True, host="hp8.local",
        hosts=(RemotePytestHost(alias="vm1", host="hp8.local"),
               RemotePytestHost(alias="vm2", host="hp-uz.local")))
    seen = {}

    class FakeExecutor:
        def __init__(self, **kwargs):
            seen["kwargs"] = kwargs

        def run_pytest_in_directory(self, command, *, cwd, task_id):
            seen["run"] = (command, cwd, task_id)
            return ExecutionResult(exit_code=0, stdout="1 passed in 0.01s",
                                   command=command)

    cell = _cross_cell_profile(
        "provider", str(provider), ["tests/test_contract.py"], "implementation",
        impl_ref, impl, 10.0, None, profile, remote_settings=settings,
        executor_factory=FakeExecutor)

    assert cell["status"] == "PASS"
    parsed = shlex.split(seen["run"][0])
    assert parsed[:3] == ["python3", "-m", "pytest"]
    assert any("_xcross_provider_test_contract.py" in arg for arg in parsed)
    assert seen["kwargs"]["pytest_remote"] is True
    assert seen["kwargs"]["pytest_remote_least_loaded"] is True
    assert [host.host for host in seen["kwargs"]["pytest_remote_hosts"]] == [
        "hp8.local", "hp-uz.local"]


# ── pytest mode with a .smoke_tests-only root and collision-safe copies ─────


def test_pytest_mode_uses_configured_roots_and_default_selected_command(tmp_path):
    profile = {k: v for k, v in _PYTEST_DEFAULT.items() if k != "selected_test_command"}
    profile["test_roots"] = [".smoke_tests"]
    files = {
        ".smoke_tests/test_base.py": "def test_base():\n    assert True\n",
        "tools/auto/probe.py": "VALUE = 0\n",
    }
    repo, base, ws, ticket = _profile(tmp_path, profile, files, name="smoke")
    commit = _change(ws, ".smoke_tests/test_new.py", "def test_new():\n    assert True\n")
    _record(ws, ticket, commit)
    profile_loaded = load_target_profile(repo, base, external=True)
    assert profile_loaded.selected_test_command is None
    assert profile_loaded.selected() == ("python3", "-m", "pytest", "{test_files}")
    h = harvest(ws, ticket, run_tests=True, budget_sec=120, profile=profile_loaded)
    assert h.verdict == "READY", [r.text for r in h.reasons if r.blocking]
    assert h.facts["test_files"] == 1
    assert h.facts.get("test_roots") == [".smoke_tests"]


def test_pytest_cross_copy_uses_xcross_names_and_the_configured_root_tag():
    import tempfile
    from scripts.judge_epic_round import _copy_tests

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        provider = tmp / "provider"
        (provider / ".smoke_tests").mkdir(parents=True)
        (provider / ".smoke_tests" / "test_x.py").write_text("def test_x():\n    assert True\n",
                                                            encoding="utf-8")
        dest = tmp / "dest"
        _git(provider, "init", "-q")
        _git(provider, "config", "user.email", "wf1@example.com")
        _git(provider, "config", "user.name", "WF1")
        _commit(provider, "pin provider tests")
        copied = _copy_tests(str(provider), [".smoke_tests/test_x.py"], str(dest), "p",
                            roots=(".smoke_tests",), cross_mode="pytest")
        assert len(copied) == 1
        copied_path = copied[0]
        assert copied_path.startswith(".smoke_tests/")
        assert "_xcross_" in copied_path and "smoke_tests" in copied_path
        assert (dest / copied_path).is_file()


# ── statuses, fail-open and the scorecard/cross agreement ──────────────────


def test_profile_command_failure_timeout_and_spawn_are_distinct(tmp_path):
    from tools.contest.target_profile import run_profile_tests

    repo, base = _target(tmp_path, _PYTEST_DEFAULT,
                         {"tests/test_base.py": "def test_base():\n    assert True\n"})
    profile = load_target_profile(repo, base, external=True)
    good = run_profile_tests(repo, profile, timeout_sec=60)
    assert good.status == "PASS"
    (repo / "tests" / "test_bad.py").write_text("def test_bad():\n    assert False\n",
                                               encoding="utf-8")
    bad = run_profile_tests(repo, profile, timeout_sec=60)
    assert bad.status == "FAIL" and not bad.passed
    # A missing executable is SPAWN_ERROR, never a pass.
    profile_broken = TargetProfile(
        version=1, test_roots=("tests",), cross_mode="pytest",
        full_test_command=("/no/such/pytest", "{test_roots}"),
        selected_test_command=("python3", "-m", "pytest", "{test_files}"))
    spawned = run_profile_tests(repo, profile_broken, timeout_sec=60)
    assert spawned.status == "SPAWN_ERROR" and not spawned.passed


def test_an_invalid_candidate_copy_cannot_change_the_pinned_profile(tmp_path):
    profile = {**_PYTEST_DEFAULT, "test_roots": ["tests"]}
    repo, base, ws, ticket = _profile(tmp_path, profile,
                                     {"tests/test_base.py": "def test_base():\n    assert True\n",
                                      "tools/auto/probe.py": "VALUE = 0\n"})
    # The candidate rewrites the profile to a root that does not exist and to an
    # invalid shape; the judge reads the base blob, so the harvest still uses it.
    _write(ws.path, "contest-target.json",
           json.dumps({**profile, "test_roots": ["tests", "tests/"]}))
    _write(ws.path, "tests/test_new.py", "def test_new():\n    assert True\n")
    _git(ws.path, "add", "-A")
    _git(ws.path, "commit", "-q", "-m", "candidate edits the profile")
    commit = _git(ws.path, "rev-parse", "HEAD")
    _record(ws, ticket, commit)
    pinned = load_target_profile(repo, base, external=True)
    assert pinned.test_roots == ("tests",)
    with pytest.raises(TargetConfigError):
        load_target_profile(ws.path, "HEAD", external=True)
    h = harvest(ws, ticket, run_tests=True, budget_sec=120, profile=pinned)
    assert h.verdict == "READY", [r.text for r in h.reasons if r.blocking]


def test_scorecard_and_changed_tests_agree_on_the_configured_roots(tmp_path):
    profile = {**_PYTEST_DEFAULT, "test_roots": ["tests"]}
    files = {"tests/test_base.py": "def test_base():\n    assert True\n",
             "tools/auto/probe.py": "VALUE = 0\n"}
    repo, base, ws, ticket = _profile(tmp_path, profile, files)
    commit = _change(ws, "tests/test_new.py", "def test_new():\n    assert True\n")
    _write(ws.path, "tools/outside.txt", "x")
    _git(ws.path, "add", "-A")
    _git(ws.path, "commit", "-q", "-m", "outside root")
    row = judge_worktree(ws.agent, str(ws.path), base, ["tools/auto/probe.py"], False,
                         profile=profile_loaded(repo, base))
    assert row["test_files"] == 1
    from scripts.judge_epic_round import changed_tests
    assert "tests/test_new.py" in changed_tests(ws.path, base, profile=profile_loaded(repo, base))
    assert "tools/outside.txt" not in changed_tests(ws.path, base, profile=profile_loaded(repo, base))


def profile_loaded(repo, base):
    return load_target_profile(repo, base, external=True)


def test_legacy_defaults_are_marked_and_still_harvestable(tmp_path):
    repo, base = _target(tmp_path, None, {"tests/test_base.py": "def test_base():\n    assert True\n"})
    warnings = []
    legacy = load_target_profile(repo, base, external=True, warn=warnings.append)
    assert legacy.mode == "LEGACY_DEFAULTS"
    assert any("LEGACY_DEFAULTS" in w for w in warnings)
    # The legacy profile is the four old roots; a tests/-only tree still runs.
    assert legacy.test_roots == ("tests", "tests_bugfix", ".smoke_tests", ".regression_tests")


def test_round_state_records_the_profile_identity_and_round_trips(tmp_path):
    repo, base = _target(tmp_path, _PYTEST_DEFAULT,
                         {"tests/test_base.py": "def test_base():\n    assert True\n"})
    profile = load_target_profile(repo, base, external=True)
    state = RoundState(round_no=1, ticket="01-x.md", base_sha=base, started_at=0.0,
                       target_path=str(repo), profile_path=profile.path,
                       profile_sha256=profile.sha256, profile_mode=profile.mode)
    data = state.to_dict()
    assert data["target_path"] == str(repo)
    assert data["profile_sha256"] == profile.sha256
    assert data["profile_mode"] == "PROFILE"
    again = RoundState.from_dict(data)
    assert again.profile_sha256 == profile.sha256
    assert again.profile_mode == "PROFILE"
    assert again.target_path == str(repo)
    # An older state without the keys still reads.
    old = {k: v for k, v in data.items()
           if k not in ("target_path", "profile_path", "profile_sha256", "profile_mode")}
    old_round = RoundState.from_dict(old)
    assert old_round.profile_sha256 is None and old_round.target_path is None


def test_round_prompt_names_the_configured_roots_and_optional_test_file(tmp_path):
    from tools.contest.runner import round_prompt

    profile = {**_PYTEST_DEFAULT, "test_roots": ["specs", "tests"],
               "test_file_required": False}
    repo, base, ws, ticket = _profile(tmp_path, profile, {"tools/auto/probe.py": "VALUE = 0\n"},
                                     name="prompt")
    loaded = load_target_profile(repo, base, external=True)
    text = round_prompt("a", ticket, base, repo=str(ws.path), target_profile=loaded)
    assert "specs / tests" in text
    assert "optional" in text


def test_round_prompt_requires_a_test_file_when_the_profile_does(tmp_path):
    from tools.contest.runner import round_prompt

    repo, base, ws, ticket = _profile(tmp_path, _PYTEST_DEFAULT,
                                     {"tools/auto/probe.py": "VALUE = 0\n"}, name="prompt2")
    loaded = load_target_profile(repo, base, external=True)
    text = round_prompt("a", ticket, base, repo=str(ws.path), target_profile=loaded)
    assert "tests" in text
    assert "fails without the change" in text


@pytest.mark.parametrize("argv, ready", [
    (["python3", "-c", "pass"], True),
    (["python3", "-c", "raise SystemExit(4)"], False),
    (["python3", "-c", "import time; time.sleep(20)"], False),
    (["/missing-326-executable"], False),
])
def test_resume_harvest_respects_pinned_optional_gate_and_status(tmp_path, argv, ready):
    from tools.contest import runner
    from tools.contest.roster import AgentSpec, ContestConfig

    data = dict(_command_profile(), full_test_command=argv, test_file_required=False)
    repo, base, ws, ticket = _profile(tmp_path, data, {"src.txt": "old"})
    commit = _change(ws, "src.txt", "changed")
    _record(ws, ticket, commit)
    profile = load_target_profile(repo, base)
    assert judge_worktree("a", str(ws.path), base, ["src.txt"], False, profile=profile)["gate"] == "ok"
    spec = AgentSpec("a", "provider", "model")
    state = RoundState(1, ticket.name, base, 0, [runner.AgentRun(spec, ws)])
    cfg = ContestConfig(agents=(spec,), harvest_budget_sec=2)
    result, = runner._plan(cfg, [ws], ticket, state, run_tests=True, target_profile=profile)
    assert (result.state == runner.AgentState.READY) == ready


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_contest_cli import (  # noqa: E402, F401
    SCENARIO_ONE_READY, _prompts, gate_key, run_fake, sandbox, spawn_holder,
)
from test_contest_target import _commit_scripts  # noqa: E402


def test_external_optional_contract_reaches_live_agents_and_saved_state(sandbox, spawn_holder):
    marker = sandbox.repo.parent / "suite-ran"
    data = {
        "version": 1, "test_roots": ["checks with spaces"], "test_file_required": False,
        "cross_mode": "command",
        "full_test_command": ["python3", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()",
                              str(marker), "{test_roots}"],
        "selected_test_command": ["python3", "check.py", "{test_files}"],
    }
    (sandbox.repo / "contest-target.json").write_text(json.dumps(data))
    _commit_scripts(sandbox)
    code, fake = run_fake(sandbox, SCENARIO_ONE_READY,
                          ["--ticket", "1", "--target", str(sandbox.repo), "--no-gate"], spawn_holder)
    assert code == 0
    prompts = [text for _, text in _prompts(fake)]
    assert prompts and any("checks with spaces" in text and "optional" in text.lower()
                           and "A test ships with the change" not in text for text in prompts)
    assert marker.exists()
    state = json.loads((sandbox.repo / "contest-out/01/state.json").read_text())
    assert len(state["agents"]) == 2 and all(a["state"] == "READY" for a in state["agents"])
    assert "judge_epic_round.py" in (sandbox.repo / "contest-out/01/SUMMARY.md").read_text()


def test_workflow_dispatch_with_real_intake_and_fake_kilo(sandbox, spawn_holder):
    """Use production dispatch to catch namespace/profile drift before Kilo starts."""
    from test_contest_cli import FakeKiloServer
    from tools.contest.workflow import WorkflowDriver

    profile = {"version": 1, "test_roots": ["tests"], "test_file_required": False,
               "cross_mode": "command",
               "full_test_command": ["python3", "-c", "pass", "{test_roots}"],
               "selected_test_command": ["python3", "-c", "pass", "{test_files}"]}
    (sandbox.repo / "contest-target.json").write_text(json.dumps(profile))
    _commit_scripts(sandbox)
    out = sandbox.repo / "contest-out/01"
    driver = WorkflowDriver(target=sandbox.repo, roster=sandbox.repo / "contest.ini")
    with FakeKiloServer(SCENARIO_ONE_READY) as fake:
        spawn_holder.append(fake)
        code = driver._invoke_runner(["run", "--ticket", "1", "--target", str(sandbox.repo),
                                      "--out", str(out), "--roster", driver.roster,
                                      "--base", "HEAD", "--legs", "1", "--no-gate"])
    assert code == 0
    data = json.loads((out / "state.json").read_text())
    assert data["profile_mode"] == "PROFILE"
    assert all(row["state"] == "READY" for row in data["agents"])
