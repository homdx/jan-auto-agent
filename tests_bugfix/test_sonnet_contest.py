"""Regression tests for defects found while reviewing the feature-a contest workflows."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from scripts import judge_epic_round as judge
from tools.contest import interface_check as ic
from tools.contest.target_profile import load_target_profile
from tests import test_contest_blackbox_auto_start as auto_start
from tests.test_judge_epic_round_target_profile import PROFILE, _agent, _good_files, _target

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_blackbox_options_first_works_from_the_real_command_line(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-m", "tools.contest", "blackbox", "--target", str(tmp_path), "validate"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
    assert "invalid choice" not in proc.stderr
    assert "--pack" in proc.stderr  # reached `validate`'s own parser


def test_comparison_counts_checks_of_an_errored_probe_as_blocked():
    probe = SimpleNamespace(id="p1", checks=[SimpleNamespace(id="c1"), SimpleNamespace(id="c2")])
    pack = SimpleNamespace(pack_id="pk", probes=[probe])
    errored = {"status": "ERROR", "checks": []}
    report = ic.build_comparison(
        1, None, "/t", "b" * 40, pack, "h", {"base::p1": errored},
        {"a": {"probes": {"p1": errored}}}, [{"name": "a", "commit": "c" * 40}])
    assert report["candidates"][0]["status"] == "ERROR"
    assert report["candidates"][0]["blocked"] == 2


def test_cross_cell_keeps_support_files_at_their_own_paths(tmp_path):
    files = dict(_good_files())
    repo_, base = _target(tmp_path, PROFILE, files)
    ws, _commit = _agent(repo_, base, tmp_path, "a", {
        "tests/conftest.py": "import pytest\n\n@pytest.fixture\ndef two():\n    return 2\n",
        "tests/data.json": '{"n": 2}\n',
        "tests/test_new.py": (
            "import json, pathlib\n\n"
            "def test_x(two):\n"
            "    data = pathlib.Path(__file__).with_name('data.json').read_text()\n"
            "    assert json.loads(data)['n'] == two\n"),
    })
    profile = load_target_profile(repo_, base, external=True)
    changed = judge.changed_tests(ws.path, base, profile=profile)
    cell = judge._cross_cell_profile("a", str(ws.path), changed, "base", base, str(repo_),
                                     120, None, profile)
    assert (cell["status"], cell["passed"], cell["total"]) == ("PASS", 1, 1), cell


# ── found after pulling the workflow commits ────────────────────────────────


def test_private_dir_under_a_symlinked_parent_is_not_reported_as_conflicting(
        tmp_path, monkeypatch, capsys):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    private = tmp_path / "link" / "private-observer"
    monkeypatch.setenv("CONTEST_ISOLATION_PRIVATE_DIR", str(private))
    auto_start._run(tmp_path, monkeypatch, explicit_root=False,
                    extra=("--observer-dir", str(private), "--dry-run"))
    err = capsys.readouterr().err
    assert "private directories differ" not in err
    assert "isolation preflight PASS" in err
