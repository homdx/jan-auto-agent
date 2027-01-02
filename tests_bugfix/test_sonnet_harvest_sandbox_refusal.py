"""A refused sandbox must be a REWORK verdict that names the refusal."""

from __future__ import annotations

import pytest

from tests.test_contest_harvest import (_accepting, _codes, _commit, _make_repo,
                                        _reason, _record, _stage_probe, _worktree)
from tools.contest.harvest import harvest
from tools.contest.isolation import BlackboxIsolationError
from tools.contest.target_profile import TargetProfile

_REFUSAL = "private directory overlaps a runtime mount"


class _Refusing:
    def build_argv(self, *args, **kwargs):
        raise BlackboxIsolationError(_REFUSAL)


_PROFILE = TargetProfile(version=1, test_roots=("tests",), cross_mode="pytest",
                         full_test_command=("python3", "-m", "pytest"),
                         selected_test_command=None)


@pytest.mark.parametrize("profile", [None, _PROFILE], ids=["legacy", "profile"])
def test_sandbox_refusal_is_reported(tmp_path, profile):
    repo, base = _make_repo(tmp_path)
    ws = _worktree(repo, base, tmp_path)
    _stage_probe(ws)
    sha = _commit(ws, "probe")
    _record(ws, "01-r1.md", commit=sha)

    result = harvest(ws, repo / "epic-tasks" / "01-r1.md", run_tests=True,
                     profile=profile, sandbox=_Refusing(),
                     private_dir=tmp_path / "private")

    assert "tests_failed" in _codes(result), _codes(result)
    assert _REFUSAL in _reason(result, "tests_failed").text
