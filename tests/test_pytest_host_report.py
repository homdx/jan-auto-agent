"""Offline checks for pytest host reporting and local load logging."""

import json
import logging
import subprocess
from collections import defaultdict
from argparse import Namespace

from scripts import pytest_host_report as report
from tools import host_load
from tools.contest import cli, gates, pytest_report


def test_decisions_and_runner_logs(tmp_path):
    agent = tmp_path / "agent"
    agent.mkdir()
    reasons = [
        "remote host vm1; PASSED (exit 0). text\n\n=== 8 passed in 2.00s ===",
        "remote host vm1; FAILED (exit 1). text\n\n1 failed, 2 passed in 6.00s",
        "remote host vm2; PASSED (exit 0). text\n\n5 passed in 3.00s",
        "local fallback; PASSED (exit 0). text\n\n4 passed in 1.00s",
    ]
    rows = [{"layer": "remote-pytest",
             "reason": "Contest runner executed this pytest command via " + reason}
            for reason in reasons]
    (agent / "decisions.jsonl").write_text(
        "\n".join(map(json.dumps, rows)) + "\n{partial", encoding="utf-8")
    (tmp_path / "runner.log").write_text(
        "_run_remote_pytest: vm1 staging preflight: Python 'python3' executable; "
        "load 4.00 / 4 CPUs = 1.00 per CPU (limit 1.60) — eligible\n"
        "_run_remote_pytest: vm1 staging preflight: Python 'python3' executable; "
        "load 8.00 / 4 CPUs = 2.00 per CPU (limit 1.60) — skipping\n"
        "agent: harvest pytest dispatched to SSH vm2 (exit 0)\n"
        "local pytest preflight: task=agent load 2.00 / 8 CPUs = 0.25 per CPU\n"
        "pytest execution finished: host=vm1 seconds=2.500 exit=0\n"
        "pytest execution finished: host=vm1 seconds=6.500 exit=1\n"
        "local harvest pytest completed: task=harvest:tests exit=1\n",
        encoding="utf-8")
    hosts = defaultdict(report.new_stats)
    report.read_decisions(agent / "decisions.jsonl", hosts)
    report.read_runner_log(tmp_path / "runner.log", hosts)
    result = report.summarize(hosts)
    assert result["vm1"]["runs"] == 2
    assert result["vm1"]["passed"] == 1
    assert result["vm1"]["median_pytest_s"] == 4
    assert result["vm1"]["total_pytest_s"] == 8
    assert result["vm1"]["total_execution_s"] == 9
    assert result["vm1"]["execution_samples"] == 2
    assert result["vm2"]["total_execution_s"] is None
    assert result["vm1"]["median_load"] == 6
    assert result["vm1"]["median_load_per_cpu"] == 1.5
    assert result["vm2"]["passed"] == 2
    assert result["local"]["passed"] == 1
    assert result["local"]["failed"] == 1
    assert result["local"]["median_load_per_cpu"] == 0.25
    assert result["vm2"]["duration_samples"] == 1


def test_cli_json_and_missing_input(tmp_path, capsys):
    assert report.main([str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {}
    try:
        report.main([str(tmp_path / "missing")])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("missing input should fail")


def test_local_load_is_best_effort(monkeypatch, caplog):
    monkeypatch.setattr(host_load.os, "getloadavg", lambda: (4.0, 0, 0))
    monkeypatch.setattr(host_load.os, "sched_getaffinity", lambda _: {0, 1}, raising=False)
    with caplog.at_level(logging.INFO):
        host_load.log_local_pytest_load(logging.getLogger("test"), "example")
    assert "load 4.00 / 2 CPUs = 2.00 per CPU" in caplog.text

    def unavailable():
        raise OSError("unavailable")

    monkeypatch.setattr(host_load.os, "getloadavg", unavailable)
    host_load.log_local_pytest_load(logging.getLogger("test"), "example")


def test_local_harvest_logs_without_changing_result(monkeypatch, caplog):
    expected = subprocess.CompletedProcess(["pytest"], 1, "failed", "")
    monkeypatch.setattr(gates, "_run_local_pytest", lambda *args, **kwargs: expected)
    with caplog.at_level(logging.INFO):
        assert gates._pytest(".", "tests") is expected
    assert "local harvest pytest completed: task=harvest:tests exit=1" in caplog.text


def test_automatic_report_uses_events_and_leg_decisions(tmp_path):
    leg = tmp_path / "round.1"
    agent = leg / "agent"
    agent.mkdir(parents=True)
    (agent / "decisions.jsonl").write_text(json.dumps({
        "layer": "remote-pytest",
        "reason": "Contest runner executed this pytest command via remote host vm1; "
                  "PASSED (exit 0). text\n\n3 passed in 2.00s",
    }) + "\n", encoding="utf-8")
    events = pytest_report.PytestEvents()
    logger = logging.getLogger("test.pytest.events")
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(events)
    try:
        logger.info("local pytest preflight: task=agent load 2.00 / 4 CPUs = 0.50 per CPU")
        logger.info("local harvest pytest completed: task=harvest:tests exit=1")
    finally:
        logger.removeHandler(events)
        logger.setLevel(previous_level)
    out = tmp_path / "round"
    pytest_report.write_report(out, events, [leg])
    data = json.loads((out / "pytest-host-report.json").read_text())
    assert data["vm1"]["passed"] == 1
    assert data["local"]["failed"] == 1
    assert data["local"]["median_load_per_cpu"] == 0.5
    assert (out / "pytest-host-report.txt").is_file()
    assert (out / "pytest-host-events.log").is_file()


def test_report_failure_does_not_change_contest_exit(monkeypatch, tmp_path):
    args = Namespace(resume=False)

    def completed(parsed):
        parsed._pytest_report_dir = tmp_path
        parsed._pytest_report_legs = []
        return 2

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(cli, "_cmd_run", completed)
    monkeypatch.setattr(pytest_report, "write_report", fail)
    assert cli.cmd_run(args) == 2


def test_missing_report_script_is_nonfatal(monkeypatch, tmp_path):
    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("report", 60)

    monkeypatch.setattr(pytest_report.subprocess, "run", fail)
    pytest_report.write_report(tmp_path, pytest_report.PytestEvents())
