"""Contestant code must not see the private black-box directory."""
import shutil
from types import SimpleNamespace

import pytest

from tools.contest import gates, isolation, workflow

pytestmark = pytest.mark.skipif(
    not shutil.which("bwrap")
    or not isolation.SandboxIsolationPolicy.discover().runtime_supported(),
    reason="needs a working bubblewrap")

_SPY = ("import pathlib, sys\n"
        "seen = pathlib.Path({secret!r}).exists()\n"
        "pathlib.Path({report!r}).write_text(str(seen))\n"
        "sys.exit(1)\n")


def test_tier_check_runs_inside_the_sandbox(tmp_path):
    private, cand = tmp_path / "private", tmp_path / "cand"
    private.mkdir()
    (private / "pack.json").write_text("secret", encoding="utf-8")
    (cand / "tests").mkdir(parents=True)
    (cand / "tests" / "test_ok.py").write_text("def test_ok():\n    pass\n",
                                               encoding="utf-8")
    (cand / "scripts").mkdir()
    (cand / "scripts" / "sync_test_tiers.py").write_text(
        _SPY.format(secret=str(private / "pack.json"),
                    report=str(cand / "seen.txt")), encoding="utf-8")
    gates.run_tests_detail(str(cand),
                           sandbox=isolation.SandboxIsolationPolicy.discover(),
                           private_dir=private)
    assert (cand / "seen.txt").read_text() == "False"


@pytest.mark.parametrize("configured", [True, False])
def test_workflow_judge_cannot_see_the_observer_directory(tmp_path, configured, monkeypatch):
    observer, host, target = (tmp_path / n for n in ("observer", "host", "target"))
    out = target / "out"
    for path in (observer, host / "scripts", out):
        path.mkdir(parents=True)
    (observer / "pack.json").write_text("secret", encoding="utf-8")
    (host / "scripts" / "judge_epic_round.py").write_text(
        _SPY.format(secret=str(observer / "pack.json"),
                    report=str(out / "seen.txt")), encoding="utf-8")
    monkeypatch.setenv("CONTEST_OBSERVER_DIR", str(observer))
    driver = SimpleNamespace(host_root=host, target=target, observer_dir=observer if configured else None,
                             _int=lambda *a: 60, _save=lambda state: None)
    current = SimpleNamespace(round_no=1, agents=[],
                              to_dict=lambda: {"agents": []})
    workflow._judge(driver, SimpleNamespace(stages={}), current, out, {})
    assert (out / "seen.txt").read_text() == "False"
