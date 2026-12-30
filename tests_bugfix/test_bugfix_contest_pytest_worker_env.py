"""Contest worker variables must not poison isolated pytest subprocesses."""

from __future__ import annotations

from pathlib import Path


def test_nested_pytest_checks_ignore_contest_worker_environment(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    plugin_dir = root / "tools" / "contest" / "pytest_plugin"
    monkeypatch.setenv("PYTEST_PLUGINS", "contest_pytest_workers")
    monkeypatch.setenv("PYTHONPATH", str(plugin_dir))
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "4")
    monkeypatch.setenv("CONTEST_PYTEST_WORKERS_FILE", str(tmp_path / "workers"))

    # These are three real regressions observed when the full suite ran in a
    # contestant Kilo session. Each child deliberately changes PYTHONPATH or
    # cwd, so it must not inherit the session-only plugin import request.
    from tests.test_326_remote_pytest import test_remote_pipeline_preserves_pytest_exit_code
    from tests.test_claimcheck_bench import test_real_checks_agree_with_recorded_truth
    from tests_bugfix.test_bugfix_harden31_a_b import test_b_the_two_runs_really_differ

    remote_ok = tmp_path / "remote-ok"
    remote_fail = tmp_path / "remote-fail"
    remote_ok.mkdir()
    remote_fail.mkdir()
    test_remote_pipeline_preserves_pytest_exit_code(
        remote_ok, "test_ok.py", 0)
    test_remote_pipeline_preserves_pytest_exit_code(
        remote_fail, "test_fail.py", 1)
    test_real_checks_agree_with_recorded_truth()
    cache_key = tmp_path / "cache-key"
    cache_key.mkdir()
    test_b_the_two_runs_really_differ(cache_key)
