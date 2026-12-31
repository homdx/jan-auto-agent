"""Contest agents get only clean, base-pinned Collect context from the host."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from tools.contest.roster import AgentSpec, ContestConfig
from tools.contest.runner import round_prompt
from tools.contest.workspace import prepare_round


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _repo_with_collect(tmp_path: Path, *, dirty: bool = False, sha_override: str = ""):
    repo = tmp_path / "target"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Collect test")
    _git(repo, "config", "user.email", "collect@example.invalid")
    (repo / "scripts").mkdir()
    (repo / "scripts/next_task.py").write_text("# next task\n")
    (repo / "scripts/append_task.py").write_text("# append task\n")
    (repo / "epic-tasks").mkdir()
    (repo / "epic-tasks/334-test.md").write_text("test ticket\n")
    (repo / "README.md").write_text("target\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    collect = repo / ".collect"
    collect.mkdir()
    (collect / "ARCHITECTURE.md").write_text("architecture map\n")
    (collect / "MODULE_MAP.md").write_text("module map\n")
    (collect / "TEST_MAP.md").write_text("test map\n")
    (collect / "collect_manifest.json").write_text(json.dumps({
        "git_sha": sha_override or base_sha,
        "dirty": dirty,
    }))
    return repo, base_sha


def _config(tmp_path: Path) -> ContestConfig:
    return ContestConfig(
        rounds_dir=str(tmp_path / "rounds"),
        agents=(AgentSpec(name="writer", provider_id="test", model_id="test"),),
    )


def test_fresh_collect_snapshot_is_copied_into_agent_worktree_and_named_in_prompt(tmp_path):
    repo, base_sha = _repo_with_collect(tmp_path)
    (workspace,) = prepare_round(repo, _config(tmp_path), 334, "HEAD", force=True)

    assert (workspace.path / ".collect/collect_manifest.json").is_file()
    assert (workspace.path / ".collect/ARCHITECTURE.md").read_text() == "architecture map\n"
    prompt = round_prompt("writer", repo / "epic-tasks/334-test.md", base_sha,
                          repo=workspace.path)
    assert "read the relevant `.collect/ARCHITECTURE.md`" in prompt
    assert "verify claims against the source and tests" in prompt
    assert "Do not edit or commit `.collect/`" in prompt


def test_dirty_or_wrong_base_collect_snapshot_is_not_staged(tmp_path):
    for label, kwargs in (
        ("dirty", {"dirty": True}),
        ("wrong-sha", {"sha_override": "0" * 40}),
    ):
        case = tmp_path / label
        case.mkdir()
        repo, _base_sha = _repo_with_collect(case, **kwargs)
        (workspace,) = prepare_round(repo, _config(case), 334, "HEAD", force=True)
        assert not (workspace.path / ".collect").exists()
        shutil.copytree(repo / ".collect", workspace.path / ".collect")
        prompt = round_prompt("writer", repo / "epic-tasks/334-test.md",
                              workspace.base_sha, repo=workspace.path)
        assert "Project structure context is available" not in prompt


def test_collect_does_not_merge_into_existing_checkout_data(tmp_path):
    from tools.contest.workspace import _stage_collect_snapshot, WorkspaceError
    import pytest
    repo, _ = _repo_with_collect(tmp_path)
    (ws,) = prepare_round(repo, _config(tmp_path), 334, "HEAD", force=True)
    artifact = ws.path / ".collect/ARCHITECTURE.md"
    artifact.write_text("local changes")
    with pytest.raises(WorkspaceError):
        _stage_collect_snapshot(repo, ws)
    assert artifact.read_text() == "local changes"
