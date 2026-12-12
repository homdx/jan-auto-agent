"""Contest integration for the optional remote pytest executor.

The regular contest bash tool is backed by Kilo and runs shell commands
outside :mod:`tools.auto.executor`. This module bridges approved pytest
permission requests and the contest judge's final harvest roots to that
executor. Everything else keeps the existing local bash path; the remote
executor itself falls back locally on SSH/load/staging failures.
"""

from __future__ import annotations

import configparser
import logging
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from tools.auto.executor import ExecutionResult, make_executor
from tools.auto.utils import is_pytest_command

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RemotePytestSettings:
    enabled: bool = False
    host: str = ""
    remote_tmp: str = "/tmp"
    max_load_per_cpu: float = 0.75
    remote_python: str = "python3"
    remote_activate: str = ""
    pytest_serial: bool = True
    timeout_sec: float = 1800.0


@dataclass(frozen=True)
class RemotePytestOutcome:
    command: str
    result: ExecutionResult
    message: str


def is_remote_pytest_request(props: dict, settings: RemotePytestSettings) -> bool:
    """Whether this permission is an enabled pytest command to intercept."""
    if not isinstance(props, dict) or props.get("permission") != "bash":
        return False
    metadata = props.get("metadata") if isinstance(props, dict) else None
    command = metadata.get("command") if isinstance(metadata, dict) else None
    return bool(settings.enabled and isinstance(command, str) and is_pytest_command(command))


def load_remote_pytest_settings(path: str | Path | None = None) -> RemotePytestSettings:
    """Read ``[executor]`` from the qwen repo's ``agents.ini``.

    Missing or malformed settings preserve the historical local bash path.
    The settings are local operator configuration; credentials are left to SSH
    config/keys and are never read from or copied into the INI file.
    """
    ini = Path(path) if path is not None else Path(__file__).resolve().parents[2] / "agents.ini"
    parser = configparser.ConfigParser(interpolation=None)
    try:
        if not ini.is_file():
            return RemotePytestSettings()
        parser.read(ini, encoding="utf-8")
        section = "executor"
        enabled = parser.getboolean(section, "pytest_remote", fallback=False)
        host = parser.get(section, "pytest_remote_host", fallback="").strip()
        try:
            max_load = parser.getfloat(section, "pytest_remote_max_load_per_cpu", fallback=0.75)
        except ValueError:
            max_load = 0.75
        if max_load <= 0:
            max_load = 0.75
        try:
            pytest_serial = parser.getboolean(section, "pytest_serial", fallback=True)
        except ValueError:
            pytest_serial = True
        # A true flag without an SSH destination is not a remote configuration.
        enabled = bool(enabled and host)
        return RemotePytestSettings(
            enabled=enabled,
            host=host,
            remote_tmp=parser.get(section, "pytest_remote_tmp", fallback="/tmp").strip() or "/tmp",
            max_load_per_cpu=max_load,
            remote_python=parser.get(section, "pytest_remote_python", fallback="python3").strip() or "python3",
            remote_activate=parser.get(section, "pytest_remote_activate", fallback="").strip(),
            pytest_serial=pytest_serial,
        )
    except (OSError, ValueError, configparser.Error, TypeError):
        return RemotePytestSettings()


def execute_approved_pytest(
    props: dict,
    worktree: str | Path,
    settings: RemotePytestSettings,
    *,
    agent: str = "contest",
    executor_factory: Callable | None = None,
) -> RemotePytestOutcome | None:
    """Run an approved pytest permission through the configured executor.

    Returns ``None`` for disabled remote mode or non-pytest bash commands, so
    callers can let the unchanged Kilo/local path execute them. When enabled,
    the command is run exactly once by the executor: remotely when healthy, or
    locally on its documented infrastructure fallback.
    """
    metadata = props.get("metadata") if isinstance(props, dict) else None
    command = metadata.get("command") if isinstance(metadata, dict) else None
    if not is_remote_pytest_request(props, settings):
        return None

    factory = executor_factory or make_executor
    worktree = Path(worktree)
    executor = factory(
        base_dir=worktree,
        timeout_sec=settings.timeout_sec,
        python_bin=sys.executable,
        pytest_serial=settings.pytest_serial,
        pytest_remote=True,
        pytest_remote_host=settings.host,
        pytest_remote_tmp=settings.remote_tmp,
        pytest_remote_max_load_per_cpu=settings.max_load_per_cpu,
        pytest_remote_python=settings.remote_python,
        pytest_remote_activate=settings.remote_activate,
    )
    result = executor.run_pytest_in_directory(command, cwd=worktree, task_id=agent)
    output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    fell_back = "pytest retried locally" in output.casefold()
    location = "local fallback" if fell_back else f"remote host {settings.host}"
    status = "PASSED" if result.passed else "FAILED"
    detail = output[-12000:]
    if len(output) > 12000:
        detail = "[earlier test output truncated]\n" + detail
    artifact_notice = next((
        line for line in output.splitlines()
        if line.startswith("[remote pytest workspace sync]")
        or line.startswith("[remote pytest artifact warning]")
    ), "")
    message = (
        f"Contest runner executed this pytest command via {location}; {status} "
        f"(exit {result.exit_code})."
    )
    if artifact_notice:
        message += " " + artifact_notice
    message += (
        " The original local Bash command was not run. "
        "Treat the output below as the command result and do not rerun it locally."
    )
    if detail:
        message += "\n\n" + detail
    return RemotePytestOutcome(command=command, result=result, message=message)


def execute_harvest_pytest(
    cwd: str | Path,
    *args: str,
    budget: float = 0.0,
    settings: RemotePytestSettings,
    agent: str = "contest",
    executor_factory: Callable | None = None,
) -> subprocess.CompletedProcess:
    """Run one judge-owned pytest root through the configured remote executor.

    Harvest roots are not Kilo tool permissions, so they need this explicit
    bridge. ``budget`` is the remaining harvest budget for this root; zero
    preserves the harvest's unbounded behavior. Executor infrastructure
    failures still use its normal local fallback.
    """
    argv = [sys.executable, "-m", "pytest", *args]
    command = shlex.join(argv)
    factory = executor_factory or make_executor
    worktree = Path(cwd)
    executor = factory(
        base_dir=worktree,
        timeout_sec=max(0.0, float(budget)),
        python_bin=sys.executable,
        # The harvest already owns suite concurrency and keeps its historical
        # pytest config/xdist behavior; don't silently append -n 0 here.
        pytest_serial=False,
        pytest_remote=True,
        pytest_remote_host=settings.host,
        pytest_remote_tmp=settings.remote_tmp,
        pytest_remote_max_load_per_cpu=settings.max_load_per_cpu,
        pytest_remote_python=settings.remote_python,
        pytest_remote_activate=settings.remote_activate,
    )
    result = executor.run_pytest_in_directory(command, cwd=worktree,
                                              task_id=f"{agent}-harvest")
    output = "\n".join(part for part in (result.stdout, result.stderr) if part).casefold()
    location = "local fallback" if "pytest retried locally" in output else f"SSH {settings.host}"
    returncode = 124 if result.timed_out and budget > 0 else result.exit_code
    _log.info("%s: harvest pytest dispatched to %s (exit %s)", agent, location, returncode)
    return subprocess.CompletedProcess(argv, returncode, result.stdout, result.stderr)
