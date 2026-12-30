"""WORKFLOW-1 regression guard: JSON profile harvest uses remote pytest when enabled."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.contest.harvest import Harvest  # noqa: E402
from tools.contest.remote_pytest import RemotePytestSettings  # noqa: E402
from tools.contest.runner import _harvest  # noqa: E402
from tools.contest.target_profile import CommandResult, TargetProfile  # noqa: E402


def test_json_profile_harvest_dispatches_to_mock_remote_executor(tmp_path, monkeypatch):
    """The bug guard is offline: the runner and remote executor are both fakes."""
    import tools.contest.runner as runner_module

    profile = TargetProfile(
        version=1,
        test_roots=("tests", "tests_bugfix"),
        cross_mode="pytest",
        full_test_command=("python3", "-m", "pytest", "{test_roots}"),
        selected_test_command=("python3", "-m", "pytest", "{test_files}"),
        mode="PROFILE",
    )
    settings = RemotePytestSettings(
        enabled=True, host="hp8.local", remote_python="/venv/bin/python3")
    workspace = SimpleNamespace(agent="agent-a", path=tmp_path)
    seen = []

    def fake_execute(argv, cwd, *, budget_sec, settings, agent):
        seen.append((argv, cwd, budget_sec, settings.host, agent))
        return CommandResult("PASS", 0, "2 passed", "", list(argv), 0.01)

    def fake_harvest(ws, ticket_path, **kwargs):
        assert kwargs["profile"] is profile
        result = kwargs["profile_pytest_runner"](
            ["python3", "-m", "pytest", "tests", "tests_bugfix"],
            cwd=ws.path, budget_sec=30.0)
        assert result.status == "PASS"
        return Harvest(verdict="READY", reasons=(), commit="abc", facts={}, elapsed=0.01)

    monkeypatch.setattr(runner_module, "execute_profile_pytest", fake_execute)
    monkeypatch.setattr(runner_module, "harvest", fake_harvest)

    result = _harvest(workspace, Path("epic-tasks/331.md"), True,
                      remote_pytest_settings=settings, target_profile=profile)

    assert result.verdict == "READY"
    assert seen == [(["python3", "-m", "pytest", "tests", "tests_bugfix"],
                     tmp_path, 30.0, "hp8.local", "agent-a")]
