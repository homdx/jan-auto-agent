"""Contest dispatch for optional remote pytest; all execution is mocked/offline."""

import sys

from tools.auto.executor import ExecutionResult
from tools.contest.remote_pytest import (
    RemotePytestSettings,
    execute_approved_pytest,
    is_remote_pytest_request,
    load_remote_pytest_settings,
)


def _props(command, call="call-1"):
    return {"permission": "bash", "metadata": {"command": command},
            "tool": {"callID": call}}


def _multiline_python_pytest():
    return (
        "export DWG2LOOK_PYTHON=/project/venv/bin/python3\n"
        "export PYTHONDONTWRITEBYTECODE=1\n"
        '"$DWG2LOOK_PYTHON" -m pytest tests/test_example.py -q 2>&1 | tail -30'
    )


def test_ini_opts_in_and_requires_host(tmp_path):
    ini = tmp_path / "agents.ini"
    ini.write_text("[executor]\npytest_remote = true\npytest_remote_host = hp8.local\n"
                   "pytest_remote_python = /venv/bin/python\npytest_serial = true\n")
    settings = load_remote_pytest_settings(ini)
    assert settings.enabled and settings.host == "hp8.local"
    assert settings.remote_python == "/venv/bin/python"
    assert settings.pytest_serial is True

    ini.write_text("[executor]\npytest_remote = true\n")
    assert load_remote_pytest_settings(ini).enabled is False


def test_missing_or_disabled_ini_keeps_local_default(tmp_path):
    assert load_remote_pytest_settings(tmp_path / "missing.ini").enabled is False
    ini = tmp_path / "agents.ini"
    ini.write_text("[executor]\npytest_remote = false\npytest_remote_host = hp8.local\n")
    assert load_remote_pytest_settings(ini).enabled is False


def test_only_pytest_bash_permission_is_intercepted():
    settings = RemotePytestSettings(enabled=True, host="hp8.local")
    assert is_remote_pytest_request(_props("python3 -m pytest tests -q"), settings)
    assert is_remote_pytest_request(_props('"$DWG2LOOK_PYTHON" -m pytest tests -q'), settings)
    assert is_remote_pytest_request(_props("pytest tests -q"), settings)
    multiline = _multiline_python_pytest()
    assert is_remote_pytest_request(_props(multiline), settings)
    assert not is_remote_pytest_request(_props("python3 scripts/check.py"), settings)
    assert not is_remote_pytest_request(
        {"permission": "external_directory", "metadata": {"command": "pytest tests"}}, settings)
    assert not is_remote_pytest_request(
        _props("pytest tests"), RemotePytestSettings(enabled=False, host="hp8.local"))
    assert not is_remote_pytest_request(
        _props(multiline), RemotePytestSettings(enabled=False, host="hp8.local"))


def test_multiline_pytest_permission_runs_through_remote_executor(tmp_path):
    seen = {}

    class FakeExecutor:
        def __init__(self, **kwargs):
            seen["kwargs"] = kwargs

        def run_pytest_in_directory(self, command, *, cwd, task_id):
            seen["run"] = (command, cwd, task_id)
            return ExecutionResult(exit_code=0, stdout="3 passed", command=command)

    command = _multiline_python_pytest()
    props = _props(command)
    outcome = execute_approved_pytest(
        props, tmp_path, RemotePytestSettings(enabled=True, host="hp8.local"),
        executor_factory=FakeExecutor,
    )

    assert outcome is not None and outcome.result.passed
    assert "remote host hp8.local" in outcome.message
    assert seen["run"] == (command, tmp_path, "contest")
    assert seen["kwargs"]["pytest_remote"] is True


def test_approved_pytest_runs_once_through_executor_and_returns_result(tmp_path):
    seen = {}

    class FakeExecutor:
        def __init__(self, **kwargs):
            seen["kwargs"] = kwargs

        def run_pytest_in_directory(self, command, *, cwd, task_id):
            seen["run"] = (command, cwd, task_id)
            return ExecutionResult(exit_code=0, stdout="2 passed in 0.10s", command=command)

    settings = RemotePytestSettings(
        enabled=True, host="hp8.local", remote_python="/venv/bin/python",
        remote_activate="source /venv/bin/activate", pytest_serial=True)
    props = _props("/venv/bin/python -m pytest tests -q")
    outcome = execute_approved_pytest(props, tmp_path, settings, agent="flash-var1",
                                      executor_factory=FakeExecutor)

    assert outcome is not None and outcome.result.passed
    assert "remote host hp8.local" in outcome.message
    assert "original local Bash command was not run" in outcome.message
    assert seen["run"] == (props["metadata"]["command"], tmp_path, "flash-var1")
    assert seen["kwargs"]["pytest_remote"] is True
    assert seen["kwargs"]["pytest_remote_host"] == "hp8.local"
    assert seen["kwargs"]["pytest_remote_python"] == "/venv/bin/python"


def test_approved_pytest_reports_copied_output_file_to_agent(tmp_path):
    class FakeExecutor:
        def __init__(self, **kwargs):
            pass

        def run_pytest_in_directory(self, command, *, cwd, task_id):
            return ExecutionResult(
                exit_code=1,
                stdout="[remote pytest artifacts copied to local worktree: report.txt]\n"
                       "FAILED tests/test_x.py::test_case\n",
                command=command,
            )

    outcome = execute_approved_pytest(
        _props("pytest tests -q > report.txt"), tmp_path,
        RemotePytestSettings(enabled=True, host="hp8.local"), executor_factory=FakeExecutor)
    assert outcome is not None
    assert "copied to local worktree: report.txt" in outcome.message
    assert "FAILED tests/test_x.py::test_case" in outcome.message


def test_remote_executor_local_fallback_is_reported_as_fallback(tmp_path):
    class FakeExecutor:
        def __init__(self, **kwargs):
            pass

        def run_pytest_in_directory(self, command, *, cwd, task_id):
            return ExecutionResult(exit_code=0,
                                   stdout="[remote pytest] SSH failed; pytest retried locally\n"
                                          "2 passed in 0.10s", command=command)

    outcome = execute_approved_pytest(
        _props(_multiline_python_pytest()), tmp_path,
        RemotePytestSettings(enabled=True, host="hp8.local"), executor_factory=FakeExecutor)
    assert outcome is not None and outcome.result.passed
    assert "local fallback" in outcome.message


def test_harvest_pytest_runs_through_remote_executor_and_keeps_budget(tmp_path):
    import shlex
    import subprocess

    from tools.contest.remote_pytest import execute_harvest_pytest

    seen = {}

    class FakeExecutor:
        def __init__(self, **kwargs):
            seen["kwargs"] = kwargs

        def run_pytest_in_directory(self, command, *, cwd, task_id):
            seen["run"] = (command, cwd, task_id)
            return ExecutionResult(exit_code=0, stdout="12 passed", command=command)

    settings = RemotePytestSettings(enabled=True, host="hp8.local",
                                    remote_python="/venv/bin/python")
    result = execute_harvest_pytest(
        tmp_path, "tests", "-v", "--durations=10", budget=77.5,
        settings=settings, agent="sensenova-var2", executor_factory=FakeExecutor,
    )

    expected = [sys.executable, "-m", "pytest", "tests", "-v", "--durations=10"]
    assert isinstance(result, subprocess.CompletedProcess)
    assert result.returncode == 0 and result.stdout == "12 passed"
    assert shlex.split(seen["run"][0]) == expected
    assert seen["run"][1:] == (tmp_path, "sensenova-var2-harvest")
    assert seen["kwargs"]["pytest_remote"] is True
    assert seen["kwargs"]["pytest_remote_host"] == "hp8.local"
    assert seen["kwargs"]["timeout_sec"] == 77.5
    assert seen["kwargs"]["pytest_serial"] is False


def test_non_pytest_command_never_constructs_executor(tmp_path):
    def forbidden_factory(**kwargs):
        raise AssertionError("non-pytest command reached executor")

    assert execute_approved_pytest(
        _props("python3 -c 'print(1)'"), tmp_path,
        RemotePytestSettings(enabled=True, host="hp8.local"),
        executor_factory=forbidden_factory) is None
