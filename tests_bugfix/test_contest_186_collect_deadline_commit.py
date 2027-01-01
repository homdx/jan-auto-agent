"""Round 186: a staged Collect snapshot is not an agent implementation."""
from __future__ import annotations

import sys
from pathlib import Path
import os
import tempfile

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_contest_runner import (  # noqa: E402
    AgentState,
    Sandbox,
    _branch_sha,
    _git,
    _run_one,
    _stall_config,
    work_edit_no_commit,
)


def _write_collect_snapshot(directory: str) -> None:
    collect = Path(directory) / ".collect"
    collect.mkdir()
    (collect / "MODULE_MAP.md").write_text("# navigation only\n", encoding="utf-8")


def test_provider_error_with_only_collect_snapshot_skips_deadline_harvest(tmp_path):
    """An unavailable model must not turn copied Collect maps into a fake patch."""
    scenario = {
        "turns": [{
            "events": ["busy"],
            "error": {
                "name": "UnknownError",
                "data": {"message": "Model not found: vendor/unavailable."},
            },
        }],
    }
    sb, _fake, harness, run, _aborted = _run_one(
        tmp_path, scenario, _stall_config(), prepare=_write_collect_snapshot
    )

    ws = sb.ws("agent-a")
    assert run.state is AgentState.ERROR
    assert run.last_error and "Model not found" in run.last_error
    assert run.deadline_commit is False
    assert run.commit is None
    assert _git(ws.path, "rev-list", "--count", f"{ws.base_sha}..HEAD") == "0"
    assert "harvest" not in run.turns[0]
    assert AgentState.HARVESTING not in harness.transitions
    assert not ws.progress_csv.exists()
    assert (ws.path / ".collect" / "MODULE_MAP.md").is_file()


def test_deadline_commit_preserves_agent_changes_but_excludes_collect(tmp_path):
    """If a turn did leave code, deadline harvesting commits that code alone."""
    import tools.contest.runner as runner

    sb = Sandbox(tmp_path)
    ws = sb.ws("agent-a")
    _write_collect_snapshot(str(ws.path))
    _git(ws.path, "add", ".collect")  # The writer may stage navigation files before stopping.
    work_edit_no_commit(str(ws.path), "")

    sha = runner._deadline_commit(ws, reason="session.error", ticket=sb.ticket_path)

    assert sha == _branch_sha(ws)
    changed = set(_git(ws.path, "show", "--name-only", "--pretty=", sha).split())
    assert changed == {"pkg/thing.py"}
    assert (ws.path / ".collect" / "MODULE_MAP.md").is_file()
    assert ".collect/MODULE_MAP.md" not in changed


def test_temp_bytecode_directory_is_scoped_to_user():
    import conftest

    owner = (str(os.getuid()) if hasattr(os, "getuid") else
             os.environ.get("USERNAME") or os.environ.get("USER") or "unknown")
    expected = Path(tempfile.gettempdir()) / f"{conftest.ROOT.name}-pycache-{owner}"
    assert Path(conftest._PYCACHE_PREFIX) == expected
