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
import math
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from tools.auto.executor import ExecutionResult, RemotePytestHost, make_executor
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
    #: 327: the ordered remote host pool. Empty keeps the legacy single-host
    #: fields above as a one-host pool.
    hosts: tuple = ()
    #: A configuration diagnostic for a malformed pool. When set, the settings
    #: are disabled (fail-open to local pytest) and the caller logs this text.
    config_error: str = ""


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

    RUN-327: a comma-separated ``pytest_remote_hosts`` value builds the ordered
    remote host pool from ``[executor.remote.<alias>]`` sections. A missing
    profile, a duplicate alias, a malformed threshold or a profile without a
    host fails open to local pytest with a ``config_error`` diagnostic. With
    ``pytest_remote_hosts`` absent, the legacy single-host settings form a
    one-host pool.
    """
    ini = Path(path) if path is not None else Path(__file__).resolve().parents[2] / "agents.ini"
    parser = configparser.ConfigParser(interpolation=None)
    try:
        if not ini.is_file():
            return RemotePytestSettings()
        parser.read(ini, encoding="utf-8")
        section = "executor"
        enabled = parser.getboolean(section, "pytest_remote", fallback=False)
        try:
            pytest_serial = parser.getboolean(section, "pytest_serial", fallback=True)
        except ValueError:
            pytest_serial = True
        # An explicitly present pytest_remote_hosts key — even an empty one —
        # selects the pool path, so a blank value is a configuration defect
        # rather than a silent fall-back to the legacy scalar host.
        if parser.has_option(section, "pytest_remote_hosts"):
            host_list = parser.get(section, "pytest_remote_hosts").strip()
            hosts, error = _parse_host_profiles(parser, section, host_list)
            if error:
                return RemotePytestSettings(config_error=error)
            if not enabled:
                return RemotePytestSettings()
            first = hosts[0]
            return RemotePytestSettings(
                enabled=enabled,
                hosts=tuple(hosts),
                host=first.host,
                remote_tmp=first.remote_tmp,
                max_load_per_cpu=first.max_load_per_cpu,
                remote_python=first.remote_python,
                remote_activate=first.remote_activate,
                pytest_serial=pytest_serial,
            )
        host = parser.get(section, "pytest_remote_host", fallback="").strip()
        try:
            max_load = parser.getfloat(section, "pytest_remote_max_load_per_cpu", fallback=0.75)
        except ValueError:
            max_load = 0.75
        if max_load <= 0:
            max_load = 0.75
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


def _parse_host_profiles(parser: configparser.ConfigParser, section: str,
                         raw: str) -> "tuple[list[RemotePytestHost], str]":
    """The ordered remote host pool from a ``pytest_remote_hosts`` value.

    Returns ``(hosts, "")`` on success or ``([], error)`` on a configuration
    defect — a missing profile, a duplicate alias, a malformed threshold or a
    profile without a host — which the caller treats as a fail-open diagnostic.
    """
    aliases: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        alias = part.strip()
        if not alias:
            continue
        if alias in seen:
            return [], f"pytest_remote_hosts lists duplicate alias {alias!r}"
        seen.add(alias)
        aliases.append(alias)
    if not aliases:
        return [], "pytest_remote_hosts names no host profiles"
    hosts: list[RemotePytestHost] = []
    for alias in aliases:
        profile = f"{section}.remote.{alias}"
        if not parser.has_section(profile):
            return [], f"pytest_remote_hosts names {alias!r} but [{profile}] is missing"
        host = parser.get(profile, "host", fallback="").strip()
        if not host:
            return [], f"[{profile}] has no host"
        try:
            cap = parser.getfloat(profile, "max_load_per_cpu", fallback=0.75)
        except ValueError:
            return [], f"[{profile}] max_load_per_cpu is not a number"
        if not math.isfinite(cap):
            return [], f"[{profile}] max_load_per_cpu must be finite"
        if cap <= 0:
            return [], f"[{profile}] max_load_per_cpu must be positive"
        tmp = parser.get(profile, "tmp", fallback="/tmp").strip() or "/tmp"
        python = parser.get(profile, "python", fallback="python3").strip() or "python3"
        activate = parser.get(profile, "activate", fallback="").strip()
        hosts.append(RemotePytestHost(
            alias=alias, host=host, remote_tmp=tmp, max_load_per_cpu=cap,
            remote_python=python, remote_activate=activate,
        ))
    return hosts, ""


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
        pytest_remote_hosts=settings.hosts,
        pytest_remote_host=settings.host,
        pytest_remote_tmp=settings.remote_tmp,
        pytest_remote_max_load_per_cpu=settings.max_load_per_cpu,
        pytest_remote_python=settings.remote_python,
        pytest_remote_activate=settings.remote_activate,
    )
    result = executor.run_pytest_in_directory(command, cwd=worktree, task_id=agent)
    output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    fell_back = "pytest retried locally" in output.casefold()
    host_label = (getattr(result, "_remote_host_label", "")
                  or getattr(result, "_remote_host", "") or settings.host)
    location = "local fallback" if fell_back else f"remote host {host_label}"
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
        pytest_remote_hosts=settings.hosts,
        pytest_remote_host=settings.host,
        pytest_remote_tmp=settings.remote_tmp,
        pytest_remote_max_load_per_cpu=settings.max_load_per_cpu,
        pytest_remote_python=settings.remote_python,
        pytest_remote_activate=settings.remote_activate,
    )
    result = executor.run_pytest_in_directory(command, cwd=worktree,
                                              task_id=f"{agent}-harvest")
    output = "\n".join(part for part in (result.stdout, result.stderr) if part).casefold()
    host_label = (getattr(result, "_remote_host_label", "")
                  or getattr(result, "_remote_host", "") or settings.host)
    location = "local fallback" if "pytest retried locally" in output else f"SSH {host_label}"
    returncode = 124 if result.timed_out and budget > 0 else result.exit_code
    _log.info("%s: harvest pytest dispatched to %s (exit %s)", agent, location, returncode)
    return subprocess.CompletedProcess(argv, returncode, result.stdout, result.stderr)


def execute_profile_pytest(
    argv,
    cwd: str | Path,
    *,
    budget_sec: float | None = None,
    settings: RemotePytestSettings,
    agent: str = "contest",
    least_loaded: bool = False,
    executor_factory: Callable | None = None,
):
    """Run a pytest command expanded from ``contest-target.json`` remotely.

    The profile remains an argv contract: only pytest commands are handed to
    the remote executor, serialized with ``shlex.join`` so spaces and shell
    metacharacters in individual argv values retain their literal meaning.
    Non-pytest profile commands return ``None`` for the profile runner to run
    locally with ``shell=False``.
    """
    from tools.contest.target_profile import CommandResult, invokes_pytest

    args = [str(part) for part in argv]
    if not settings.enabled or not invokes_pytest(args):
        return None
    # The executor has its own, narrower detector and raises for what it does not
    # recognise (`coverage run -m pytest`, `tox exec pytest`): run those locally.
    if not is_pytest_command(shlex.join(args)):
        return None

    worktree = Path(cwd)
    command = shlex.join(args)
    factory = executor_factory or make_executor
    timeout = max(0.0, float(budget_sec or 0.0))
    executor = factory(
        base_dir=worktree,
        timeout_sec=timeout,
        python_bin=sys.executable,
        # A profile owns the full argv and pytest.ini policy; don't append -n 0.
        pytest_serial=False,
        pytest_remote=True,
        pytest_remote_hosts=settings.hosts,
        pytest_remote_host=settings.host,
        pytest_remote_tmp=settings.remote_tmp,
        pytest_remote_max_load_per_cpu=settings.max_load_per_cpu,
        pytest_remote_python=settings.remote_python,
        pytest_remote_activate=settings.remote_activate,
        # Cross-test cells use the same all-host CPU preflight and
        # least-loaded-first ordering as the legacy cross-test runner.
        pytest_remote_least_loaded=bool(least_loaded),
    )
    started = time.monotonic()
    result = executor.run_pytest_in_directory(command, cwd=worktree,
                                               task_id=f"{agent}-profile")
    duration = time.monotonic() - started
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    fell_back = "pytest retried locally" in output.casefold()
    host_label = (getattr(result, "_remote_host_label", "")
                  or getattr(result, "_remote_host", "") or settings.host)
    location = "local fallback" if fell_back else f"SSH {host_label}"
    if result.timed_out:
        status = "TIMEOUT"
    elif result.exit_code < 0:
        status = "SPAWN_ERROR"
    else:
        status = "PASS" if result.exit_code == 0 else "FAIL"
    _log.info("%s: profile pytest dispatched to %s (%s, exit %s)",
              agent, location, status, result.exit_code)
    return CommandResult(
        status=status,
        exit_code=result.exit_code,
        stdout=result.stdout,
        stderr=result.stderr,
        command=args,
        duration=duration,
        error=(result.traceback if status == "SPAWN_ERROR" else ""),
    )
