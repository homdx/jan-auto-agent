"""Offline regressions retained from review of post-339 patches."""

from __future__ import annotations

import subprocess

from tools.contest import interface_check as ic
from tools.contest import plan_input

from test_fix_339_regression import _ok, _prepared, _repo, _task


def test_malformed_cited_symbol_is_refused_before_verification(tmp_path):
    repo = _repo(tmp_path)
    calls = []
    result, _calls, plan = _prepared(
        repo,
        [_task(extra={"cited_locations": [
            {"file": "pkg/a.py", "symbol": 3}
        ]})],
        verify=_ok(calls),
    )

    assert not result.ok
    assert result.refusal.kind == "malformed_plan"
    assert calls == []
    assert plan_input.list_eligible_tasks(repo, plan, "HEAD") == []


def test_materialize_commit_accepts_legacy_100664_tree_mode(tmp_path):
    repo = tmp_path / "legacy-tree"
    repo.mkdir()

    def git(*args: str, stdin: bytes | None = None) -> str:
        result = subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            input=stdin,
            capture_output=True,
            check=True,
        )
        return result.stdout.strip().decode()

    git("init", "-q")
    blob = git("hash-object", "-w", "--stdin", stdin=b"legacy\n")
    tree = git(
        "hash-object", "-t", "tree", "-w", "--literally", "--stdin",
        stdin=b"100664 old.txt\0" + bytes.fromhex(blob),
    )
    commit = git("commit-tree", tree, "-m", "legacy tree")

    out = ic.materialize_commit(repo, commit, tmp_path / "out")

    target = out / "old.txt"
    assert target.read_bytes() == b"legacy\n"
    assert not target.stat().st_mode & 0o111
