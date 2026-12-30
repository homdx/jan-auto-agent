"""Contest dispatch for optional remote pytest; all execution is mocked/offline."""

import sys

import pytest

from tools.auto.executor import ExecutionResult, RemotePytestHost
from tools.contest.remote_pytest import (
    RemotePytestSettings,
    execute_approved_pytest,
    execute_profile_pytest,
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


def test_json_profile_pytest_argv_uses_remote_executor_and_keeps_budget(tmp_path):
    import shlex

    seen = {}

    class FakeExecutor:
        def __init__(self, **kwargs):
            seen["kwargs"] = kwargs

        def run_pytest_in_directory(self, command, *, cwd, task_id):
            seen["run"] = (command, cwd, task_id)
            return ExecutionResult(exit_code=0, stdout="8 passed", command=command)

    argv = ["python3", "-m", "pytest", "tests", "tests_bugfix",
            "--junitxml=out dir/report.xml"]
    settings = RemotePytestSettings(
        enabled=True, hosts=(RemotePytestHost(alias="vm1", host="hp8.local"),),
        host="hp8.local", remote_python="/venv/bin/python3")
    result = execute_profile_pytest(
        argv, tmp_path, budget_sec=81.5, settings=settings,
        agent="profile-agent", executor_factory=FakeExecutor)

    assert result.status == "PASS" and result.exit_code == 0
    assert shlex.split(seen["run"][0]) == argv
    assert seen["run"][1:] == (tmp_path, "profile-agent-profile")
    assert seen["kwargs"]["pytest_remote"] is True
    assert seen["kwargs"]["pytest_remote_hosts"] == settings.hosts
    assert seen["kwargs"]["pytest_remote_python"] == "/venv/bin/python3"
    assert seen["kwargs"]["timeout_sec"] == 81.5
    assert seen["kwargs"]["pytest_serial"] is False


def test_json_profile_non_pytest_command_does_not_dispatch_remote(tmp_path):
    def forbidden_factory(**kwargs):
        raise AssertionError("non-pytest JSON command reached remote executor")

    assert execute_profile_pytest(
        ["python3", "scripts/check_contract.py", "tests"], tmp_path,
        settings=RemotePytestSettings(enabled=True, host="hp8.local"),
        executor_factory=forbidden_factory) is None


def test_json_profile_remote_executor_local_fallback_still_returns_local_result(tmp_path):
    class FakeExecutor:
        def __init__(self, **kwargs):
            pass

        def run_pytest_in_directory(self, command, *, cwd, task_id):
            return ExecutionResult(
                exit_code=0,
                stdout="[remote pytest] SSH failed; pytest retried locally\n5 passed",
                command=command,
            )

    result = execute_profile_pytest(
        ["python3", "-m", "pytest", "tests"], tmp_path,
        settings=RemotePytestSettings(enabled=True, host="hp8.local"),
        executor_factory=FakeExecutor)

    assert result.status == "PASS"
    assert result.stdout.endswith("5 passed")


def test_non_pytest_command_never_constructs_executor(tmp_path):
    def forbidden_factory(**kwargs):
        raise AssertionError("non-pytest command reached executor")

    assert execute_approved_pytest(
        _props("python3 -c 'print(1)'"), tmp_path,
        RemotePytestSettings(enabled=True, host="hp8.local"),
        executor_factory=forbidden_factory) is None


# ── 327: ordered remote host pool ──────────────────────────────────────────────

_TWO_PROFILES = (
    "[executor]\n"
    "pytest_remote = true\n"
    "pytest_remote_hosts = vm1, vm2\n"
    "[executor.remote.vm1]\n"
    "host = hp8.local\n"
    "tmp = /tmp\n"
    "max_load_per_cpu = 0.75\n"
    "python = /p1/venv/bin/python\n"
    "activate = source /p1/venv/bin/activate\n"
    "[executor.remote.vm2]\n"
    "host = hp9.local\n"
    "tmp = /scratch/pytest\n"
    "max_load_per_cpu = 0.90\n"
    "python = /p2/venv/bin/python3\n"
    "activate = source /p2/venv/bin/activate\n"
)


def test_327_loads_ordered_host_profiles_with_their_own_settings(tmp_path):
    ini = tmp_path / "agents.ini"
    ini.write_text(_TWO_PROFILES)
    settings = load_remote_pytest_settings(ini)

    assert settings.enabled
    assert [host.alias for host in settings.hosts] == ["vm1", "vm2"]
    vm1, vm2 = settings.hosts
    assert vm1.host == "hp8.local"
    assert vm1.remote_tmp == "/tmp"
    assert vm1.max_load_per_cpu == 0.75
    assert vm1.remote_python == "/p1/venv/bin/python"
    assert vm1.remote_activate == "source /p1/venv/bin/activate"
    assert vm2.host == "hp9.local"
    assert vm2.remote_tmp == "/scratch/pytest"
    assert vm2.max_load_per_cpu == 0.90
    assert vm2.remote_python == "/p2/venv/bin/python3"
    assert vm2.remote_activate == "source /p2/venv/bin/activate"
    # The settings also surface the first profile for the legacy scalar fields.
    assert settings.host == "hp8.local"


def test_327_legacy_single_host_config_keeps_one_host_pool(tmp_path):
    ini = tmp_path / "agents.ini"
    ini.write_text("[executor]\npytest_remote = true\npytest_remote_host = hp8.local\n"
                   "pytest_remote_python = /venv/bin/python\n")
    settings = load_remote_pytest_settings(ini)
    assert settings.enabled and settings.host == "hp8.local"
    # No pytest_remote_hosts key → the scalar fields remain the single-host pool.
    assert settings.hosts == ()
    assert settings.config_error == ""


@pytest.mark.parametrize("extra, fragment", [
    ("pytest_remote_hosts = vm1, missing\n[executor.remote.vm1]\nhost = hp8.local\n",
     "is missing"),
    ("pytest_remote_hosts = vm1, vm1\n[executor.remote.vm1]\nhost = hp8.local\n",
     "duplicate alias"),
    ("pytest_remote_hosts = vm1\n[executor.remote.vm1]\nhost = hp8.local\nmax_load_per_cpu = abc\n",
     "not a number"),
    ("pytest_remote_hosts = vm1\n[executor.remote.vm1]\nhost = hp8.local\nmax_load_per_cpu = nan\n",
     "must be finite"),
    ("pytest_remote_hosts = vm1\n[executor.remote.vm1]\nhost = hp8.local\nmax_load_per_cpu = inf\n",
     "must be finite"),
    ("pytest_remote_hosts = vm1\n[executor.remote.vm1]\nmax_load_per_cpu = 0.5\n",
     "has no host"),
    ("pytest_remote_hosts = vm1\n[executor.remote.vm1]\nhost = hp8.local\nmax_load_per_cpu = 0\n",
     "must be positive"),
    ("pytest_remote_hosts = \n", "names no host profiles"),
])
def test_327_malformed_pool_fails_open_to_local_pytest(tmp_path, extra, fragment):
    ini = tmp_path / "agents.ini"
    ini.write_text("[executor]\npytest_remote = true\n" + extra)
    settings = load_remote_pytest_settings(ini)
    assert settings.enabled is False
    assert settings.hosts == ()
    assert fragment in settings.config_error


def test_327_approved_pytest_forwards_the_host_pool(tmp_path):
    seen = {}

    class FakeExecutor:
        def __init__(self, **kwargs):
            seen["kwargs"] = kwargs

        def run_pytest_in_directory(self, command, *, cwd, task_id):
            return ExecutionResult(exit_code=0, stdout="3 passed", command=command)

    hosts = (RemotePytestHost(alias="vm1", host="hp8.local",
                              remote_python="/venv/bin/python"),)
    outcome = execute_approved_pytest(
        _props("pytest tests -q"), tmp_path,
        RemotePytestSettings(enabled=True, host="hp8.local", hosts=hosts),
        executor_factory=FakeExecutor)
    assert outcome is not None and outcome.result.passed
    assert seen["kwargs"]["pytest_remote_hosts"] == hosts
    assert seen["kwargs"]["pytest_remote_host"] == "hp8.local"


def test_327_approved_pytest_reports_the_host_that_ran(tmp_path):
    class FakeExecutor:
        def __init__(self, **kwargs):
            pass

        def run_pytest_in_directory(self, command, *, cwd, task_id):
            result = ExecutionResult(exit_code=0, stdout="2 passed", command=command)
            result._remote_host = "hp9.local"
            return result

    settings = RemotePytestSettings(
        enabled=True, host="hp8.local",
        hosts=({"alias": "vm2", "host": "hp9.local"},))
    outcome = execute_approved_pytest(
        _props("pytest tests -q"), tmp_path, settings, executor_factory=FakeExecutor)

    assert outcome is not None
    assert "remote host hp9.local" in outcome.message


def test_327_harvest_pytest_forwards_the_host_pool(tmp_path):
    import shlex
    import subprocess

    from tools.contest.remote_pytest import execute_harvest_pytest

    seen = {}

    class FakeExecutor:
        def __init__(self, **kwargs):
            seen["kwargs"] = kwargs

        def run_pytest_in_directory(self, command, *, cwd, task_id):
            return ExecutionResult(exit_code=0, stdout="12 passed", command=command)

    hosts = (RemotePytestHost(alias="vm2", host="hp9.local",
                              remote_tmp="/scratch/pytest",
                              remote_python="/p2/venv/bin/python3"),)
    result = execute_harvest_pytest(
        tmp_path, "tests", budget=60.0,
        settings=RemotePytestSettings(enabled=True, host="hp9.local", hosts=hosts),
        agent="sensenova-var2", executor_factory=FakeExecutor)
    assert isinstance(result, subprocess.CompletedProcess)
    assert result.returncode == 0
    assert seen["kwargs"]["pytest_remote_hosts"] == hosts


def test_327_disabled_remote_mode_clears_the_host_pool(tmp_path):
    ini = tmp_path / "agents.ini"
    ini.write_text("[executor]\npytest_remote = true\n"
                   "pytest_remote_hosts = vm1\n[executor.remote.vm1]\nhost = hp8.local\n"
                   "max_load_per_cpu = 0.75\n")
    settings = load_remote_pytest_settings(ini)
    assert settings.enabled is True
    assert len(settings.hosts) == 1
    # Disabling remote mode still clears the pool.
    ini.write_text("[executor]\npytest_remote = false\n"
                   "pytest_remote_hosts = vm1\n[executor.remote.vm1]\nhost = hp8.local\n")
    disabled = load_remote_pytest_settings(ini)
    assert disabled.enabled is False
    assert disabled.hosts == ()
