"""Regression tests from the second feature-a review (head 9eb74d2)."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tools.contest import gates, isolation, workspace
from tools.contest import remote_pytest as rp


@pytest.mark.skipif(not shutil.which("bwrap"), reason="needs bubblewrap")
def test_sandboxed_suite_runs_under_the_host_interpreter(tmp_path):
    policy = isolation.SandboxIsolationPolicy.discover()
    if not policy.runtime_supported():
        pytest.skip(policy.unsupported_reason())
    (tmp_path / "cand" / "tests").mkdir(parents=True)
    (tmp_path / "cand" / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8")
    (tmp_path / "private").mkdir()
    summary, tail = gates.run_tests_detail(
        str(tmp_path / "cand"), sandbox=policy, private_dir=tmp_path / "private")
    assert "tests:PASS" in summary, tail


@pytest.mark.parametrize("argv", [["coverage", "run", "-m", "pytest"],
                                  ["tox", "exec", "pytest"]])
def test_wrapper_pytest_command_falls_back_to_local(tmp_path, argv):
    settings = rp.RemotePytestSettings(enabled=True)
    assert rp.execute_profile_pytest(argv, tmp_path, settings=settings) is None


def test_staged_collect_maps_are_never_committable(tmp_path):
    def git(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c",
                               "user.email=t@t", *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "c")
    sha = git(repo, "rev-parse", "HEAD")
    (repo / ".collect").mkdir()
    (repo / ".collect" / "collect_manifest.json").write_text(
        json.dumps({"git_sha": sha, "dirty": False}), encoding="utf-8")
    clone = tmp_path / "ws"
    git(tmp_path, "clone", "-q", str(repo), str(clone))
    ws = workspace.Workspace.__new__(workspace.Workspace)
    for name, value in (("agent", "a"), ("path", clone), ("base_sha", sha)):
        object.__setattr__(ws, name, value)
    assert workspace._stage_collect_snapshot(repo, ws)
    assert (clone / ".collect" / "collect_manifest.json").is_file()
    assert git(clone, "status", "--porcelain", "--untracked-files=all") == ""
