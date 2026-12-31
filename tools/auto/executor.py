"""tools/auto/executor.py — AUTO-C1: Sandboxed task executor.

Provides a thin, testable runner that:

  1. Prepares a clean per-task workspace under ``.agent/workspace/<task_id>/``.
  2. Copies task target files into the workspace so the executed code runs
     against the version the Coder produced (not the live repo).
  3. Runs the task's ``acceptance_check`` shell command (or falls back to
     ``python <target>`` / ``pytest``) with a wall-clock timeout.
  4. Captures stdout, stderr, exit code, and a parsed traceback snippet.
  5. Returns a structured :class:`ExecutionResult` — never raises on
     subprocess failure, only on infra errors.

**No network** — the child process inherits an environment where
``http_proxy`` / ``https_proxy`` are cleared and ``PYTHONDONTWRITEBYTECODE``
is set, but otherwise the host environment is used.  A proper network
namespace would require root; the conservative approach here is to leave
full isolation to the CI environment and focus on reproducibility and
timeout enforcement.

Public surface consumed by the Coder loop (AUTO-C2/C3)::

    from tools.auto.executor import Executor, ExecutionResult

    executor = Executor(
        base_dir        = Path("."),          # repo root
        workspace_root  = Path(".agent/workspace"),
        timeout_sec     = 120,                # 0 = disabled (infinite hang risk — see below)
    )

    result: ExecutionResult = executor.run(task)
    # task is a dict with at least:
    #   acceptance_check  — shell command to run
    #   target_files      — list[str] of relative paths
    #   id                — task id (used as workspace sub-dir name)

    result.passed   # True  iff exit_code == 0
    result.exit_code
    result.stdout
    result.stderr
    result.timed_out
    result.traceback   # last traceback block extracted from stderr, or ""

Configuration (agents.ini [auto])
-----------------------------------
exec_timeout_sec   — per-execution wall-clock cap in seconds (default 120).

Configuration (agents.ini [executor])
-------------------------------------
pytest_serial      — run a workspace pytest in-process (``-n 0``) instead of
                     the xdist worker pool the project's ``addopts`` asks for
                     (default true; RUN-3). One acceptance check is one file.
                     0 disables the timeout entirely — the subprocess runs
                     forever if it blocks (e.g. a script that prompts for
                     console input).  Only set to 0 intentionally.

Remote pytest over SSH (326)
----------------------------
pytest_remote                  — run pytest acceptance commands on a remote
                                 SSH host instead of locally (default false).
pytest_remote_host             — SSH destination accepted by the local
                                 ``ssh`` client (a config alias or user@host).
pytest_remote_tmp              — remote staging root (default ``/tmp``).
pytest_remote_max_load_per_cpu — overload threshold: remote 1-minute load
                                 average divided by logical CPU count, above
                                 which pytest runs locally (default 0.75).
pytest_remote_python           — interpreter for pytest on the remote host
                                 (default ``python3``).
pytest_remote_activate         — optional remote shell command run before
                                  pytest (e.g. ``source …/bin/activate``).

Remote pytest host pool (327)
-----------------------------
pytest_remote_hosts            — an ordered, comma-separated list of host
                                 profile names to try in order (e.g.
                                 ``vm1, vm2``); each is defined in its own
                                 ``[executor.remote.<alias>]`` section (``host``,
                                 ``tmp``, ``max_load_per_cpu``, ``python``,
                                 ``activate``). A host whose preflight reports
                                 it overloaded or unavailable is skipped, the
                                 next host is tried, and pytest runs locally
                                 only after no host can complete the run. When
                                 this key is absent, the scalar
                                 ``pytest_remote_host`` settings form a one-host
                                 pool.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
from tools.llm_stream import _name_is_not_a_credential
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from tools.agent_trace import tracer
from tools.host_load import log_local_pytest_load, log_pytest_elapsed
from tools.process_reap import stop_signals_held
from tools.auto.utils import (   # RUN-3 / 326 remote pytest
    PYTEST_TOKENS, _basename, _command_word, is_pytest_command,
    is_xdist_flag, pytest_argv_start, pytest_piece_spans,
)

logger = logging.getLogger(__name__)

# Proxy server variables are cleared for subprocesses; no_proxy is a bypass list and stays.
_PROXY_SERVER_VARS = (
    "http_proxy", "HTTP_PROXY",
    "https_proxy", "HTTPS_PROXY",
    "ftp_proxy",  "FTP_PROXY",
    "all_proxy",  "ALL_PROXY",
)

# Output captured from stdout and stderr is capped, so runaway output cannot fill memory.
_MAX_OUTPUT_CHARS = 64_000
#: REL-1 #1: a command whose stdout or stderr file grows past this is killed. The text
#: kept is `_MAX_OUTPUT_CHARS` anyway; this only stops a runaway writer filling the disk.
_MAX_OUTPUT_FILE_BYTES = 64 * 1024 * 1024
#: How often `_wait_bounded` looks at the output files while the command runs.
# Poll often enough that a fast writer cannot fill a temporary filesystem
# between output-size checks.  Output is still written to files (not buffered
# in Python), and the post-exit size check below covers the race where the
# child exits between a timeout and the next sample.
_OUTPUT_POLL_SEC = 0.01

# Maximum traceback snippet length returned in ExecutionResult.traceback.
_MAX_TRACEBACK_CHARS = 4_000

# RUN-3: serial pytest flag: "-n 0" overrides the project's xdist addopts; disabling the plugin would break the run.
_PYTEST_SERIAL_FLAG = "-n 0"

# Config files pytest reads for addopts, in its precedence order; the first one present wins.
_PYTEST_CONFIG_FILES = ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini",
                        "setup.cfg")

# ── 326: remote pytest over SSH ───────────────────────────────────────────────
#: The 1-minute load average and logical CPU count the preflight reads on the
#: remote host: one line with the load average (first field of /proc/loadavg),
#: one line with the logical CPU count (schedulable threads, hyperthreads included).
_REMOTE_PREFLIGHT_CMD = "cut -d' ' -f1 /proc/loadavg 2>/dev/null; nproc 2>/dev/null"
#: A sentinel the remote shell prints after pytest, so a valid completed pytest
#: result can be told apart from an SSH transport failure (which carries no
#: sentinel). The final matching stdout line is authoritative; earlier matches
#: are preserved as possible test output.
_REMOTE_RC_MARKER = "__JAN_REMOTE_RC__"
#: Best-effort remote cleanup gets its own small budget. Worktree sync uses the
#: remaining remote-operation budget instead.
_REMOTE_CLEANUP_TIMEOUT = 30.0
_REMOTE_ARTIFACT_BASELINE = ".jan_remote_pytest_baseline.json"
_REMOTE_ARTIFACT_RESULT = ".jan_remote_pytest_result.json"
_REMOTE_ARTIFACT_BASELINE_SCRIPT = r"""
import json, os, stat, sys
ignored = {".git", ".agent", ".pytest_cache", ".pytest_basetemp", ".cell_tmp", "__pycache__", ".mypy_cache", ".tox", ".venv", "venv", "node_modules"}
manifest = sys.argv[1]
files = {}
dirs_seen = []
for root, dirs, names in os.walk(".", followlinks=False):
    dirs[:] = [name for name in dirs if name not in ignored and not os.path.islink(os.path.join(root, name))]
    for name in dirs:
        path = os.path.join(root, name)
        dirs_seen.append(os.path.relpath(path, ".").replace(os.sep, "/"))
    for name in names:
        path = os.path.join(root, name)
        rel = os.path.relpath(path, ".").replace(os.sep, "/")
        if rel == manifest or name.endswith((".pyc", ".pyo")) or os.path.islink(path):
            continue
        try:
            info = os.stat(path, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            files[rel] = [info.st_size, info.st_mtime_ns, info.st_ctime_ns]
with open(manifest, "w", encoding="utf-8") as stream:
    json.dump({"files": files, "dirs": sorted(dirs_seen)}, stream, separators=(",", ":"))
"""
_REMOTE_ARTIFACT_SYNC_SCRIPT = r"""
import io, json, os, stat, sys, tarfile
baseline_name, result_name = sys.argv[1:3]
ignored = {".git", ".agent", ".pytest_cache", ".pytest_basetemp", ".cell_tmp", "__pycache__", ".mypy_cache", ".tox", ".venv", "venv", "node_modules"}
def inventory():
    files = {}
    dirs_found = []
    for root, dirs, names in os.walk(".", followlinks=False):
        dirs[:] = [name for name in dirs if name not in ignored and not os.path.islink(os.path.join(root, name))]
        for name in dirs:
            path = os.path.join(root, name)
            dirs_found.append(os.path.relpath(path, ".").replace(os.sep, "/"))
        for name in names:
            path = os.path.join(root, name)
            rel = os.path.relpath(path, ".").replace(os.sep, "/")
            if rel in {baseline_name, result_name} or name.endswith((".pyc", ".pyo")) or os.path.islink(path):
                continue
            try:
                info = os.stat(path, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                files[rel] = [info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    return files, dirs_found
with open(baseline_name, encoding="utf-8") as stream:
    before = json.load(stream)
after, after_dirs = inventory()
before_files = before["files"]
before_dirs = set(before["dirs"])
changed = sorted(path for path, state in after.items() if before_files.get(path) != state)
deleted = sorted(set(before_files) - set(after))
created_dirs = sorted(set(after_dirs) - before_dirs)
deleted_dirs = sorted(before_dirs - set(after_dirs))
manifest = json.dumps({"changed": changed, "deleted": deleted,
                       "created_dirs": created_dirs, "deleted_dirs": deleted_dirs},
                      separators=(",", ":")).encode("utf-8")
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as archive:
    for path in changed:
        archive.add(path, arcname=path, recursive=False)
    info = tarfile.TarInfo(result_name)
    info.size = len(manifest)
    archive.addfile(info, io.BytesIO(manifest))
"""


class _RemoteInfraError(Exception):
    """Remote SSH/transfer/launch failed before a valid completed pytest result.

    Raised by the remote staging helpers and mapped to a local fallback run by
    :meth:`Executor._run_remote_pytest`; never escapes into ``run()``.
    """

# Directories left out when mirroring base_dir into a task workspace (VCS, the agent's own state, caches).
_MIRROR_IGNORE = shutil.ignore_patterns(
    ".git", ".agent", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".venv", "venv", "node_modules", ".tox", "*.egg-info",
)

#: HARDEN-29 A: the registry, one JSON list of directory names, that records
#: every workspace this executor created. `_prune_old_workspaces` only ever
#: deletes a directory whose name is in it — a directory without the mark is
#: not the executor's, so it is never a candidate.
_WORKSPACE_REGISTRY = ".agent-workspaces.json"

#: 333-F2: a Windows absolute path (`C:\repo\...`, `C:/repo/...`, `\\srv\share\...`) —
#: invisible to the Unix-style checks (`no '/'`, `not startswith("/")`) that
#: `_read_workspace_registry` uses to recognise an old-format registry of simple names.
_WIN_ABS_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


# Result dataclass

@dataclass
class ExecutionResult:
    """Structured result of one executor run.

    Attributes
    ----------
    exit_code:
        Return code of the child process.  ``-1`` when the process could
        not be started (infra error) or was killed by timeout.
    stdout:
        Captured standard output (may be truncated to ``_MAX_OUTPUT_CHARS``).
    stderr:
        Captured standard error (may be truncated).
    timed_out:
        ``True`` if the process was killed because it exceeded
        ``timeout_sec``.
    traceback:
        Last Python traceback block extracted from *stderr*, or ``""`` if
        none found.  Useful for feeding compact error context into the Coder.
    command:
        The shell command string that was executed (for logging/tracing).
    task_id:
        The task id this result belongs to.
    """

    exit_code: int = -1
    stdout:    str = ""
    stderr:    str = ""
    timed_out: bool = False
    traceback: str = ""
    command:   str = ""
    task_id:   str = ""

    # ── Derived ───────────────────────────────────────────────────────────────

    @property
    def passed(self) -> bool:
        """``True`` iff the process exited with code 0 and did not time out."""
        return self.exit_code == 0 and not self.timed_out

    def summary(self) -> str:
        """One-line human-readable summary for logging / progress display."""
        if self.timed_out:
            return f"[{self.task_id}] TIMEOUT  cmd={self.command!r}"
        status = "PASS" if self.passed else f"FAIL(rc={self.exit_code})"
        return f"[{self.task_id}] {status}  cmd={self.command!r}"

    def to_dict(self) -> dict:
        """Serialisable dict — matches the schema the Coder loop expects."""
        return {
            "exit_code": self.exit_code,
            "stdout":    self.stdout,
            "stderr":    self.stderr,
            "timed_out": self.timed_out,
            "traceback": self.traceback,
            "command":   self.command,
            "task_id":   self.task_id,
            "passed":    self.passed,
        }


@dataclass(frozen=True)
class RemotePytestHost:
    """One configured remote SSH host profile (RUN-327).

    A profile owns its SSH destination, temporary staging root, load
    threshold, remote Python and optional activation command. The preflight
    reads the logical CPU count from the host itself, so hosts with different
    core counts are evaluated against their own CPUs and their own thresholds.
    """

    alias: str = ""
    host: str = ""
    remote_tmp: str = "/tmp"
    max_load_per_cpu: float = 0.75
    remote_python: str = "python3"
    remote_activate: str = ""


def _safe_load_cap(value) -> float:
    """A positive load cap from *value*, or the default on garbage.

    Fail-open: a malformed or non-positive threshold degrades to the default
    rather than raising into a run.
    """
    try:
        cap = float(value)
    except (TypeError, ValueError):
        return 0.75
    return cap if math.isfinite(cap) and cap > 0 else 0.75


# Executor

class Executor:
    """Sandboxed runner for autonomous task acceptance checks.

    Parameters
    ----------
    base_dir:
        The repo root.  Target files are resolved relative to this path.
    workspace_root:
        Parent directory under which per-task subdirectories are created.
        Defaults to ``<base_dir>/.agent/workspace``.
    timeout_sec:
        Wall-clock limit for each subprocess invocation.  ``0`` disables
        the timeout — the child process can run forever (dangerous if the
        acceptance_check script blocks waiting for console input).  Any
        positive value is enforced; ``subprocess.TimeoutExpired`` is caught
        and mapped to ``ExecutionResult.timed_out = True``.
    python_bin:
        Python interpreter used when the acceptance check is a bare
        ``pytest`` or starts with ``python``.  Defaults to ``sys.executable``
        so the same interpreter that runs the agent is used.
    max_retained_workspaces:
        Every call to :meth:`run` mirrors the *entire* repo (AUTO-FIX-1)
        into ``<workspace_root>/<task_id>/`` and that directory is never
        removed on its own — it sticks around after the run returns so a
        failing acceptance check can be inspected on disk. In auto mode
        each task gets its own id (AUTO-T1, AUTO-T2, ...) and
        ``_check_regressions`` re-runs the executor for every already-DONE
        task after each commit, so without a bound the workspace directory
        accumulates one full copy of the repo per task/regression-check
        forever, filling the disk on any run with more than a handful of
        tasks. After each :meth:`run`, the oldest sibling task workspaces
        beyond this count are pruned (the one just created is always kept).
        ``0`` disables pruning entirely (old behaviour). Default ``5``.
    pytest_serial:
        RUN-3: run a workspace pytest in-process (``-n 0``) instead of
        letting the project's ``addopts = -n auto`` spawn a worker pool for
        a single file (``[executor] pytest_serial``, default ``True``). The
        flag is appended only when the project's pytest config actually
        asks for a pool — a project without pytest-xdist never sees an
        unknown ``-n``. ``False`` keeps the project's own xdist settings.
    """

    def __init__(
        self,
        base_dir:       str | Path,
        workspace_root: Optional[str | Path] = None,
        timeout_sec:    float = 120,
        python_bin:     Optional[str] = None,
        max_retained_workspaces: int = 5,
        pytest_serial:  bool = True,
        # 326: remote pytest over SSH — all optional, disabled by default.
        pytest_remote:  bool = False,
        pytest_remote_host: str = "",
        pytest_remote_tmp: str = "/tmp",
        pytest_remote_max_load_per_cpu: float = 0.75,
        pytest_remote_python: str = "python3",
        pytest_remote_activate: str = "",
        # 327: ordered remote host pool. A sequence of RemotePytestHost
        # profiles (or duck-typed objects with the same attributes); when
        # empty, the single scalar host above is a one-host pool.
        pytest_remote_hosts: tuple = (),
        # Cross-judge cells opt in to preflighting the whole pool and selecting
        # the least-loaded eligible host. Other remote pytest callers preserve
        # the configured failover order.
        pytest_remote_least_loaded: bool = False,
    ) -> None:
        self._base_dir      = Path(base_dir).resolve()
        self._workspace_root = (
            Path(workspace_root).resolve()
            if workspace_root is not None
            else self._base_dir / ".agent" / "workspace"
        )
        self._timeout_sec = max(0.0, float(timeout_sec))
        self._python_bin  = python_bin or sys.executable
        self._max_retained_workspaces = max(0, int(max_retained_workspaces))
        self._pytest_serial = bool(pytest_serial)
        # 326: remote pytest over SSH. A malformed load cap falls back to 0.75
        # (fail-open: bad config degrades to the default, never raises).
        self._pytest_remote = bool(pytest_remote)
        self._pytest_remote_host = (pytest_remote_host or "").strip()
        self._pytest_remote_tmp = ((pytest_remote_tmp or "").strip() or "/tmp")
        self._pytest_remote_max_load_per_cpu = _safe_load_cap(pytest_remote_max_load_per_cpu)
        self._pytest_remote_python = ((pytest_remote_python or "").strip() or "python3")
        self._pytest_remote_activate = (pytest_remote_activate or "").strip()
        # 327: the ordered remote host pool. An explicit pool wins; otherwise
        # the legacy scalar host is treated as a one-host pool. A pool entry
        # without a host is dropped (fail-open), so an all-empty pool degrades
        # to local execution rather than raising.
        self._pytest_hosts = self._build_pytest_hosts(
            pytest_remote_hosts, self._pytest_remote_host, self._pytest_remote_tmp,
            self._pytest_remote_max_load_per_cpu, self._pytest_remote_python,
            self._pytest_remote_activate,
        )
        self._pytest_remote_least_loaded = bool(pytest_remote_least_loaded)
        # The addopts scan is cached per repo, since the regression loop re-runs the executor after each commit (RUN-3).
        self._xdist_pool_requested: Optional[bool] = None

    @staticmethod
    def _build_pytest_hosts(hosts, host: str, remote_tmp: str, cap: float,
                            python: str, activate: str) -> "tuple[RemotePytestHost, ...]":
        """The ordered remote host pool, as a tuple of :class:`RemotePytestHost`.

        A non-empty *hosts* sequence wins (its entries are normalised and any
        entry without a host is dropped); otherwise the legacy scalar settings
        form a one-host pool. An empty result means "no remote host", which the
        caller treats as local execution.
        """
        if hosts:
            profiles = []
            for entry in hosts:
                profile = Executor._normalise_host(entry)
                if profile.host:
                    profiles.append(profile)
            return tuple(profiles)
        if host:
            return (RemotePytestHost(
                host=host, remote_tmp=remote_tmp, max_load_per_cpu=cap,
                remote_python=python, remote_activate=activate,
            ),)
        return ()

    @staticmethod
    def _normalise_host(entry) -> "RemotePytestHost":
        """Normalise one host-pool entry to a :class:`RemotePytestHost`.

        Accepts a :class:`RemotePytestHost` itself, a duck-typed object with
        the same attributes, or a mapping. Every field is sanitised, so a
        malformed entry degrades to safe defaults (fail-open).
        """
        if isinstance(entry, RemotePytestHost):
            return entry
        if isinstance(entry, dict):
            def _get(key: str, default):
                return entry.get(key, default)
        else:
            def _get(key: str, default):
                return getattr(entry, key, default)
        return RemotePytestHost(
            alias=str(_get("alias", "") or "").strip(),
            host=str(_get("host", "") or "").strip(),
            remote_tmp=str(_get("remote_tmp", "/tmp") or "/tmp").strip() or "/tmp",
            max_load_per_cpu=_safe_load_cap(_get("max_load_per_cpu", 0.75)),
            remote_python=str(_get("remote_python", "python3") or "python3").strip() or "python3",
            remote_activate=str(_get("remote_activate", "") or "").strip(),
        )

    # ── Public API ────────────────────────────────────────────────────────────

    def run(self, task: dict) -> ExecutionResult:
        """Execute the acceptance check for *task* and return the result.

        The acceptance check is run inside a temporary per-task workspace
        directory.  If *task* has ``target_files``, those files are copied
        from ``base_dir`` into the workspace before the command runs so that
        the check exercises the files the Coder produced (not stale repo
        state).

        Parameters
        ----------
        task:
            A task dict (at minimum: ``id``, ``acceptance_check``,
            ``target_files``).

        Returns
        -------
        ExecutionResult
            Always returns — never raises on subprocess failures.

        Raises
        ------
        ValueError
            If *task* is missing the ``id`` field (programming error by
            the caller).
        """
        # A task id of None is treated as empty, so the documented ValueError is raised instead of an AttributeError (audit).
        task_id = (task.get("id") or "").strip()
        if not task_id:
            raise ValueError("Executor.run(): task dict must have a non-empty 'id' field")

        acceptance_check = (task.get("acceptance_check") or "").strip()
        target_files     = task.get("target_files") or []

        # Build the workspace for this task.
        workspace = self._prepare_workspace(task_id, target_files)

        # Resolve the command to run.
        command = self._resolve_command(acceptance_check, target_files, workspace)

        # Serial pytest is applied after the command is resolved and checked, so the checked command gets the flag (RUN-3).
        command = self._serialise_pytest(command)

        # Unix no-op builtins run without a shell, so creative and docs tasks with the default check work on Windows too (AUTO-CR-12).
        _norm = (command or "").strip().lower().rstrip(";")
        if _norm in ("true", ":"):
            logger.info("executor run: task=%s no-op acceptance (%r) → pass", task_id, command)
            return ExecutionResult(exit_code=0, command=command, task_id=task_id)
        if _norm == "false":
            logger.info("executor run: task=%s no-op acceptance (%r) → fail", task_id, command)
            return ExecutionResult(exit_code=1, command=command, task_id=task_id)

        # 326: remote pytest over SSH. Only a pytest acceptance command may be
        # dispatched remotely; classification uses the same is_pytest_command the
        # serialiser uses, so the two can never disagree. The no-op early returns
        # above and the run_raw() path keep their existing local behaviour.
        if self._pytest_remote and is_pytest_command(command):
            logger.info(
                "executor run: task=%s remote pytest enabled (%r) → remote dispatch",
                task_id, _redact_command(command),
            )
            return self._run_remote_pytest(command, workspace, task_id)

        logger.info(
            "executor run: task=%s cmd=%r cwd=%s",
            task_id, _redact_command(command), workspace,
        )

        # Execute.
        if is_pytest_command(command):
            result = self._execute_local_pytest(command, cwd=workspace, task_id=task_id)
        else:
            result = self._execute(command, cwd=workspace, task_id=task_id)
        logger.info("executor result: %s", result.summary())
        return result

    def run_raw(self, command: str, cwd: Optional[Path] = None) -> ExecutionResult:
        """Run an arbitrary shell command, bypassing workspace setup.

        Useful for testing specific commands directly without a full task dict.

        Parameters
        ----------
        command:
            Shell command string to run.
        cwd:
            Working directory.  Defaults to ``base_dir``.

        Returns
        -------
        ExecutionResult
            task_id will be ``""`` since this is a raw run.
        """
        return self._execute(command, cwd=cwd or self._base_dir, task_id="")

    def run_pytest_in_directory(self, command: str, cwd: str | Path | None = None,
                                task_id: str = "") -> ExecutionResult:
        """Run a pytest shell command in an existing worktree.

        Used by contest tool dispatch, where the model's current worktree must
        be tested as-is instead of copied into an Executor task workspace.
        Non-pytest commands are deliberately rejected by this entry point;
        callers keep their existing local shell path for those commands.
        """
        if not is_pytest_command(command):
            raise ValueError("run_pytest_in_directory requires a pytest command")
        worktree = Path(cwd) if cwd is not None else self._base_dir
        command = self._serialise_pytest(command)
        if self._pytest_remote:
            return self._run_remote_pytest(command, worktree, task_id)
        return self._execute_local_pytest(command, cwd=worktree, task_id=task_id)

    def _execute_local_pytest(self, command: str, *, cwd: Path,
                              task_id: str, _timeout: float | None = None) -> ExecutionResult:
        """Run local pytest through Bash with ``pipefail`` on POSIX hosts.

        A common test command pipes pytest through ``tail`` for readable
        output. Without pipefail the shell reports tail's zero status even
        when pytest failed. Use the same pipeline status rule as the remote
        runner, including for its infrastructure fallbacks; leave Windows
        shell behavior unchanged.
        """
        log_local_pytest_load(logger, task_id)
        if os.name == "nt":
            shell_command = command
        else:
            shell_command = f"bash -o pipefail -c {shlex.quote(command)}"
        started = time.monotonic()
        result = self._execute(shell_command, cwd=cwd, task_id=task_id, _timeout=_timeout)
        log_pytest_elapsed(logger, "local", time.monotonic() - started, result.exit_code)
        result.command = _redact_command(command)
        return result

    # ── Workspace setup ───────────────────────────────────────────────────────

    def _mirror_ignore(self, workspace: Optional[Path] = None):
        """The ``copytree`` ignore callable for the repo mirror.

        On top of :data:`_MIRROR_IGNORE`:

        * AUDIT-10: the workspace root itself. A ``workspace_root`` configured
          inside ``base_dir`` at a path the static list does not name (say
          ``<repo>/ws``) was mirrored into the workspace being populated —
          ``ws/T1/ws/T1/…`` — until the path length or the disk ran out.
          CC review fixes 49: only a root that lies *inside* ``base_dir`` is
          skipped. A root above it (``workspace_root`` = the repo's parent)
          holds every file of the repo, and skipping "everything under the
          root" mirrored nothing at all. *workspace*, the directory being
          populated, is always skipped — it is the one place the copy can
          recurse into, wherever the root is.
        * AUDIT-21: a symlink whose target resolves outside ``base_dir``, and
          a directory link back to one of its own ancestors (a cycle).
          ``symlinks=False`` follows links, so a link to ``/etc`` or ``~``
          used to copy the outside data into the workspace the acceptance
          check runs in — the opposite of what the comment beside it promised.
        """
        try:
            base_real = self._base_dir.resolve()
            ws_real = self._workspace_root.resolve()
            target = workspace.resolve() if workspace is not None else None
        except (OSError, RuntimeError):
            return _MIRROR_IGNORE
        ws_inside = base_real in ws_real.parents

        def ignore(dirpath, names):
            skipped = set(_MIRROR_IGNORE(dirpath, names))
            for name in names:
                if name in skipped:
                    continue
                entry = Path(dirpath) / name
                try:
                    real = entry.resolve()
                except (OSError, RuntimeError):
                    skipped.add(name)
                    continue
                if ws_inside and (real == ws_real or ws_real in real.parents):
                    skipped.add(name)
                    continue
                if target is not None and (real == target or target in real.parents):
                    skipped.add(name)
                    continue
                if entry.is_symlink() and real != base_real and base_real not in real.parents:
                    logger.warning(
                        "_prepare_workspace: not mirroring %s — symlink resolves "
                        "outside %s", entry, base_real,
                    )
                    skipped.add(name)
                    continue
                if entry.is_symlink() and real.is_dir():
                    # A link back to the directory it sits in (or one above
                    # it) is a cycle copytree would follow forever.
                    try:
                        here = Path(dirpath).resolve()
                    except (OSError, RuntimeError):
                        here = None
                    if here is not None and (real == here or real in here.parents):
                        skipped.add(name)
            return skipped

        return ignore

    def _prepare_workspace(self, task_id: str, target_files: list[str]) -> Path:
        """Create the per-task workspace and populate it for acceptance_check.

        The workspace is ``<workspace_root>/<task_id>/``.  It is recreated
        fresh on each call so stale artefacts from previous attempts don't
        interfere.

        Population happens in two passes: first the whole repo (``base_dir``)
        is mirrored in, so files the acceptance_check needs but that aren't
        listed in ``target_files`` — pre-existing tests, conftest.py,
        fixtures, sibling modules — are present; then each entry in
        ``target_files`` is re-copied on top to guarantee the freshest
        on-disk version wins regardless of mirror timing.

        Parameters
        ----------
        task_id:
            Used as the subdirectory name.
        target_files:
            Repo-relative paths.  Files that don't exist in *base_dir* are
            skipped with a warning (they may be newly created by the Coder
            and not yet on disk).

        Returns
        -------
        Path
            The workspace directory (guaranteed to exist).
        """
        workspace = self._workspace_root / _safe_dir_name(task_id)
        # Wipe and recreate for a clean run.
        if workspace.exists():
            shutil.rmtree(workspace)
        workspace.mkdir(parents=True, exist_ok=True)
        # HARDEN-29 A: the executor owns the workspace it just made; the mark is
        # what pruning may later use to tell it from an unrelated directory that
        # happens to live under the same root.
        self._mark_workspace(workspace)

        # The whole repo is mirrored into the workspace before target files are overlaid, so checks can see helpers (AUTO-FIX-1).
        try:
            shutil.copytree(
                self._base_dir, workspace,
                ignore=self._mirror_ignore(workspace), dirs_exist_ok=True,
                # A link inside base_dir is copied as its target, so the workspace holds no links;
                # a link whose target leaves base_dir is skipped by _mirror_ignore (AUDIT-21).
                symlinks=False,
            )
        except (OSError, shutil.Error) as exc:
            logger.warning(
                "_prepare_workspace: could not fully mirror %s into %s (%s) — "
                "acceptance_check may still fail on files outside target_files",
                self._base_dir, workspace, exc,
            )

        tracer.event(
            source="executor",
            target="workspace",
            kind="phase_transition",
            params={
                "phase":      "files_preparing",
                "status":     "started",
                "task":       task_id,
                "file_count": len(target_files),
                "files":      target_files,
            },
        )

        copied: list[str] = []
        missing: list[str] = []
        base_resolved = self._base_dir.resolve()
        workspace_resolved = workspace.resolve()
        for rel in target_files:
            # A target path must stay inside base_dir and the workspace; absolute or ../ paths are refused (SECURITY).
            src = self._base_dir / rel
            dst = workspace / rel
            try:
                src.resolve().relative_to(base_resolved)
                dst.resolve().relative_to(workspace_resolved)
            except ValueError:
                logger.warning(
                    "_prepare_workspace: %r escapes base_dir/workspace — "
                    "skipping copy", rel,
                )
                missing.append(rel)
                continue
            if not src.exists():
                logger.debug(
                    "_prepare_workspace: %r not found in base_dir — skipping copy", rel
                )
                missing.append(rel)
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            # A target that is a directory is skipped instead of aborting the copy of the remaining files (AUTO-FIX).
            try:
                shutil.copy2(src, dst)
            except (IsADirectoryError, OSError) as exc:
                logger.warning(
                    "_prepare_workspace: could not copy %r into workspace "
                    "(%s) — skipping", rel, exc,
                )
                missing.append(rel)
                continue
            logger.debug("_prepare_workspace: copied %s → %s", src, dst)
            copied.append(rel)

        tracer.event(
            source="executor",
            target="workspace",
            kind="phase_transition",
            params={
                "phase":         "files_preparing",
                "status":        "done",
                "task":          task_id,
                "files_copied":  len(copied),
                "files_missing": len(missing),
                "copied":        copied,
                "missing":       missing,
            },
        )

        # The workspace is stamped with the current time, so pruning by mtime is meaningful (AUTO-FIX-2).
        try:
            os.utime(workspace, None)
        except OSError as exc:
            logger.warning(
                "_prepare_workspace: could not refresh mtime for %s (%s) — "
                "workspace pruning order may be unreliable", workspace, exc,
            )

        self._prune_old_workspaces(keep=workspace)

        return workspace

    def _read_workspace_registry(self) -> set[str]:
        """The directory names this executor marked as its own workspaces.

        HARDEN-29 A: fail-open. A registry that is missing, unreadable or not a
        JSON list is an empty set, so pruning simply finds no candidate and
        deletes nothing — never the wrong directory.

        Old registries (plain list of names) are treated as "no marks" so that
        directories previously marked under other roots are never deleted.
        """
        path = self._registry_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        if not isinstance(data, list):
            return set()
        # Backward compat: if the list contains simple names (no '/' and not
        # an absolute path), treat it as an old-format registry and return
        # empty set so nothing is pruned until new workspaces are recorded.
        # 333-F2: a Windows path ("C:\\repo\\.agent\\workspace\\T1") has no '/' and does
        # not start with one either, but _mark_workspace stores
        # str(workspace.resolve()) — on Windows that is a drive or UNC path. Read
        # it as the absolute mark it is, not as an old-format name: a registry of
        # such paths read as "old format" prunes nothing and the per-task
        # mirrors accumulate unbounded.
        if data and all(
            isinstance(x, str) and not '/' in x and not x.startswith("/")
            and not _WIN_ABS_PATH_RE.match(x)
            for x in data
        ):
            return set()
        return {str(x) for x in data if isinstance(x, str)}

    def _mark_workspace(self, workspace: Path) -> None:
        """Record *workspace* as one this executor created (HARDEN-29 A).

        The registry lives beside ``workspace_root`` (see ``_registry_path``),
        never inside a workspace, so it is not mirrored into a task and cannot
        be mistaken for task output. A failed write only disables pruning — it
        never raises.
        """
        try:
            names = self._read_workspace_registry()
        except Exception:  # noqa: BLE001 — the mark is best-effort, pruning may then just find no candidates
            names = set()
        names.add(str(workspace.resolve()))
        registry = self._registry_path()
        try:
            registry.parent.mkdir(parents=True, exist_ok=True)
            tmp = registry.with_name(f"{registry.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(sorted(names), indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, registry)
        except OSError as exc:
            logger.warning(
                "_mark_workspace: could not record %s (%s) — "
                "workspace pruning is disabled for this root", workspace, exc,
            )

    def _registry_path(self) -> Path:
        """The ownership registry's location (HARDEN-29 A).

        The registry lives *beside* ``workspace_root`` — the default
        ``.agent/workspace`` keeps it at ``.agent/.agent-workspaces.json`` —
        never inside ``workspace_root``, so the per-task workspace mirrors
        are the only entries that directory ever lists, and never inside a
        workspace itself, so a registry write cannot refresh a workspace's
        mtime (the stamp that orders pruning).
        """
        return self._workspace_root.parent / _WORKSPACE_REGISTRY

    def _prune_old_workspaces(self, keep: Path) -> None:
        """Remove old per-task workspace mirrors beyond the retention limit.

        Each task workspace is a full copy of the repo (AUTO-FIX-1). Auto
        mode runs many tasks (AUTO-T1, AUTO-T2, ...) and re-runs the
        executor for every DONE task on each commit (AUTO-G5 regression
        checks), so without pruning these directories accumulate forever
        and fill the disk. Keep only the ``max_retained_workspaces`` most
        recently modified sibling directories (plus the one just built).

        HARDEN-29 A: only directories this executor created are ever pruned
        (a directory without the executor's mark is never a candidate), and
        the source repository, every ancestor of it and anything that
        contains it are never deleted, marked or not. A ``workspace_root``
        that would put the source among the candidates therefore prunes
        nothing rather than delete it.
        """
        if self._max_retained_workspaces <= 0:
            return
        try:
            siblings = [
                p for p in self._workspace_root.iterdir()
                if p.is_dir() and p != keep
            ]
        except (OSError, FileNotFoundError):
            return
        marked = self._read_workspace_registry()
        base_resolved = self._base_dir.resolve()

        def _is_protected(p: Path) -> bool:
            """True when *p* is (or contains) the source repository.

            The source repo, every ancestor of it and anything that contains
            it are never pruned, marked or not — an explicit shared
            ``workspace_root`` must not make the agent delete its own base.
            """
            try:
                p_res = p.resolve()
            except OSError:
                return True
            try:
                base_resolved.relative_to(p_res)
                return True
            except ValueError:
                return False

        siblings = [p for p in siblings if str(p.resolve()) in marked and not _is_protected(p)]
        removed: set[str] = set()
        # Oldest first among the other task workspaces; a sibling removed mid-scan must not raise (BUGFIX).
        def _safe_mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0
        siblings.sort(key=_safe_mtime)
        # The keep sibling is always kept, so the rest are trimmed to limit - 1, oldest first.
        excess = len(siblings) - max(self._max_retained_workspaces - 1, 0)
        for old in siblings[:max(excess, 0)]:
            try:
                mark = str(old.resolve())
                shutil.rmtree(old)
                removed.add(mark)
                logger.debug("_prune_old_workspaces: removed stale workspace %s", old)
            except OSError as exc:
                logger.warning(
                    "_prune_old_workspaces: could not remove %s (%s)", old, exc
                )
        self._forget_workspaces(removed)

    def _forget_workspaces(self, removed: set[str]) -> None:
        """Drop the marks of workspaces that are gone from the registry.

        The registry is append-only otherwise: every pruned directory would
        leave its path behind, and a long ``--auto`` run grows the file for
        ever. A mark whose directory no longer exists is dropped with them.
        A failed write keeps the longer registry — harmless, pruning only
        ever deletes a directory that exists.
        """
        try:
            marks = self._read_workspace_registry()
        except Exception:  # noqa: BLE001 — best-effort, like _mark_workspace
            return
        kept = {m for m in marks if m not in removed and Path(m).exists()}
        if kept == marks:
            return
        registry = self._registry_path()
        try:
            tmp = registry.with_name(f"{registry.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(sorted(kept), indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, registry)
        except OSError as exc:
            logger.warning("_forget_workspaces: could not trim %s (%s)", registry, exc)

    # ── Command resolution ────────────────────────────────────────────────────

    # Shell tokens never safe in an LLM-generated acceptance_check: a defence-in-depth blocklist, not a sandbox.
    _BLOCKED_COMMAND_PATTERNS: tuple[str, ...] = (
        "rm ",  "rm\t",              # file deletion (rm -rf /, rm -rf ~, …)
        "rmdir",                     # directory removal
        "sudo",                      # privilege escalation
        "chmod", "chown",            # permission changes
        "dd ",  "dd\t",              # disk writes (dd if=/dev/zero …)
        "mkfs",                      # filesystem formatting
        "> /",  ">/",                # redirect to absolute path
        "curl ", "wget ",            # outbound network (proxy-bypass, exfil)
        "nc ", "netcat",             # raw network
        ":(){:|:&};:",               # fork bomb
        "shutdown", "reboot", "halt",# system control
        "systemctl",                 # service control
    )

    @staticmethod
    def _dequote(command: str) -> str:
        r"""Strip shell quoting/escaping characters from *command*.

        A word-boundary scan is trivially evaded by quoting a token's own
        characters — ``r"m"``, ``cu''rl``, ``su\do`` — which breaks the
        ``\b…\b`` match without changing what the shell ultimately executes.
        The architect's acceptance_check is derived from repo file contents it
        was shown, so an obfuscated command is reachable by injection, not only
        by hallucination. Removing the quoting/escaping characters the shell
        itself would strip defeats the cheap obfuscations; it is still
        best-effort, not a shell parser (``$(echo rm)`` is not covered).
        """
        return command.translate(str.maketrans("", "", "\"'`\\"))

    @staticmethod
    def _check_command_safety(command: str) -> tuple[bool, str]:
        """Return *(safe, reason)* — ``safe=False`` blocks execution.

        Scans for shell tokens that should never appear in an acceptance-check
        command.  This is a best-effort defence against an LLM-generated
        command that would delete files, escalate privileges, or exfiltrate data.
        It does NOT replace a proper sandbox; it catches common cases fast.
        """
        import re as _re
        lower = command.lower()
        # Scan the de-quoted form too so quoted-obfuscated tokens still match.
        dequoted = Executor._dequote(lower)
        for pattern in Executor._BLOCKED_COMMAND_PATTERNS:
            token = pattern.strip().lower()
            if token.isalpha():
                # Whole-word matches only, so ordinary commands such as terraform are not flagged (as in coder.py).
                if (
                    _re.search(r"\b" + _re.escape(token) + r"\b", lower)
                    or _re.search(r"\b" + _re.escape(token) + r"\b", dequoted)
                ):
                    return False, f"blocked pattern {pattern!r} in acceptance_check"
            elif pattern in lower or pattern in dequoted:
                # Shell metacharacters have no word boundary, so they keep the substring check.
                return False, f"blocked pattern {pattern!r} in acceptance_check"
        return True, ""

    def _resolve_command(
        self,
        acceptance_check: str,
        target_files: list[str],
        workspace: Path,
    ) -> str:
        """Return the shell command string to execute.

        Rules (in priority order):

        1. If *acceptance_check* is non-empty, validate it and use it.
        2. If *target_files* has exactly one ``.py`` file, fall back to
           ``python <file>``.
        3. Otherwise fall back to ``pytest`` (runs the full test suite).

        The ``python`` token at the start of a command is rewritten to use
        ``self._python_bin`` so the same interpreter as the agent is used.

        Additionally, if the first argument of the acceptance_check is a bare
        filename (no directory separator) and that basename matches the basename
        of exactly one target file, the bare name is replaced with the full
        workspace-relative path.  This fixes the case where the Architect
        writes ``bash generateAllureReport.sh`` but the file was copied into a
        subdirectory (e.g. ``dockerfiles/allure-generator/generateAllureReport.sh``).
        """
        if acceptance_check:
            safe, reason = self._check_command_safety(acceptance_check)
            if not safe:
                # A blocked check fails the task with "false" rather than falling back to pytest, which would run the whole repo's tests (AUTO-BUG).
                logger.error(
                    "_resolve_command: [SAFETY] %s — acceptance_check "
                    "blocked; failing the check rather than substituting "
                    "an unrelated one that could spuriously pass", reason,
                )
                return "false"
            resolved = self._resolve_bare_filename(acceptance_check, target_files)
            return self._rewrite_python(resolved)

        py_files = [f for f in target_files if f.endswith(".py")]
        if len(py_files) == 1:
            # The fallback does not run an unvalidated target path; the refusal is checked first (SECURITY).
            try:
                (workspace / py_files[0]).resolve().relative_to(workspace.resolve())
            except ValueError:
                logger.error(
                    "_resolve_command: [SAFETY] %r escapes the workspace — "
                    "failing the check rather than running a file outside it",
                    py_files[0],
                )
                return "false"
            # Quoting is per platform: cmd.exe ignores single quotes, so a POSIX-only quote would break Windows (AUTO-FIX).
            def _quote(s: str) -> str:
                if os.name == "nt":
                    return subprocess.list2cmdline([s])
                return shlex.quote(s)

            return f"{_quote(self._python_bin)} {_quote(py_files[0])}"

        return "pytest"

    @staticmethod
    def _resolve_bare_filename(command: str, target_files: list[str]) -> str:
        """Replace a bare filename argument with the matching target-file path.

        When the acceptance_check's *first non-flag token* is a plain filename
        (contains no ``/`` or ``\\``), look for a target file whose basename
        matches it.  If exactly one match is found, rewrite that token to the
        full relative path so the command resolves correctly inside the
        workspace (where files land at their repo-relative sub-paths, not at
        the workspace root).

        Example::

            command      = "bash generateAllureReport.sh"
            target_files = ["dockerfiles/allure-generator/generateAllureReport.sh"]
            → returns   "bash dockerfiles/allure-generator/generateAllureReport.sh"

        No rewrite is done when:
        - The token already contains a path separator (already qualified).
        - Zero or multiple target files share that basename (ambiguous).
        - The command has no recognisable bare-filename token.
        """
        try:
            parts = shlex.split(command)
        except ValueError:
            return command  # un-parseable shell quoting — leave untouched

        # The first filename-like argument (not a flag, not path-qualified) is the rewrite candidate; the executable is skipped.
        _SHELL_OPS = frozenset({"&&", "||", ";", "|", "&"})
        # Any shell metacharacter in the raw command forces the word-boundary rewrite, so redirects survive intact.
        _REWRITE_PRESERVE_OPS = frozenset({"&&", "||", ";", "|", "&", ">", "<"})
        for idx, part in enumerate(parts):
            if idx == 0:
                continue  # executable — never a filename target
            if part.startswith("-"):
                continue  # flag — skip
            if "/" in part or "\\" in part:
                # An already path-qualified token is not a candidate; keep scanning for a bare filename (BUGFIX).
                continue  # already path-qualified — not a candidate, keep scanning
            if part in _SHELL_OPS:
                return command  # compound command — stop scanning; no safe rewrite
            # A bare argument token is checked by basename against exactly one target file.
            basename = part
            matches = [tf for tf in target_files if Path(tf).name == basename]
            if len(matches) == 1:
                full_path = matches[0]
                # Route to the word-boundary rewrite when the command has any metacharacter, so redirects are not turned into argv (BUGFIX).
                if any(op in command for op in _REWRITE_PRESERVE_OPS):
                    # re.sub gets a callable replacement, so backslashes in a path are not read as group references (bugfix).
                    import re as _re_local
                    rewritten = _re_local.sub(
                        r"(?<!\S)" + _re_local.escape(basename) + r"(?!\S)",
                        lambda _m, _p=full_path: _p,
                        command,
                        count=1,
                    )
                else:
                    parts[idx] = full_path
                    rewritten = shlex.join(parts)
                logger.debug(
                    "_resolve_bare_filename: rewrote %r → %r (matched target %r)",
                    command, rewritten, full_path,
                )
                return rewritten
            # Zero or multiple matches — continue scanning subsequent tokens.

        return command

    def _serialise_pytest(self, command: str) -> str:
        """Append ``-n 0`` to a pytest run so the workspace stays in-process (RUN-3).

        No-op when ``pytest_serial`` is off, when *command* is not a pytest
        invocation, when the command already chooses a worker count (an
        explicit ``-n 4`` in an acceptance check is the Architect's decision),
        or when the project's pytest config asks for no pool at all — there
        is nothing to suppress, and on a project without pytest-xdist the
        flag would be an unrecognised argument that turns every green check
        into a fake exit 4.
        """
        if not self._pytest_serial or not is_pytest_command(command):
            return command
        try:
            shlex.split(command, posix=(os.name != "nt"))
        except ValueError:
            return command          # un-parseable quoting — don't guess at the flags
        command = command.rstrip()
        if not self._pytest_config_requests_pool():
            return command
        # The flag goes at the end of each pytest run, not at the end of the line.
        for start, end in reversed(pytest_piece_spans(command)):
            parts = shlex.split(command[start:end], posix=(os.name != "nt"))
            if any(is_xdist_flag(p) for p in parts[1:]):
                continue
            command = f"{command[:end]} {_PYTEST_SERIAL_FLAG}{command[end:]}"
        return command

    def _pytest_config_requests_pool(self) -> bool:
        """Cached: does this repo's pytest config (or ``PYTEST_ADDOPTS``) ask for xdist workers?"""
        if self._xdist_pool_requested is None:
            self._xdist_pool_requested = pytest_config_requests_pool(self._base_dir)
        return self._xdist_pool_requested

    def _rewrite_python(self, command: str) -> str:
        """Replace a leading ``python`` / ``python3`` token with the real interpreter path.

        This ensures ``python -m pytest`` runs under the agent's own venv
        rather than whatever ``python`` resolves to in the PATH.
        """
        stripped = command.lstrip()
        # quoted: a path with a space ("/Users/Jane Doe/.venv/bin/python") split into two words
        python = subprocess.list2cmdline([self._python_bin]) if os.name == "nt" else shlex.quote(self._python_bin)
        for token in ("python3 ", "python "):
            if stripped.startswith(token):
                return python + " " + stripped[len(token):]
        if stripped in ("python", "python3"):
            return python
        return command

    # ── Subprocess execution ──────────────────────────────────────────────────

    def _execute(
        self,
        command: str,
        *,
        cwd: Path,
        task_id: str,
        _argv: Optional[list] = None,
        _shell: bool = True,
        _timeout: Optional[float] = None,
        _tail_capture: bool = False,
    ) -> ExecutionResult:
        """Run *command* as a shell subprocess and return a structured result.

        Parameters
        ----------
        command:
            Shell command string.
        cwd:
            Working directory for the child process.  When called from
            :meth:`run` this is the per-task workspace, which :meth:`_build_env`
            places first on the child's ``PYTHONPATH``.  :meth:`run_raw` calls
            with ``base_dir`` (or an explicit override) and keeps its behaviour.
        task_id:
            Attached to the returned :class:`ExecutionResult`.
        _argv:
            326: when given, *command* is the human-readable/redaction string and
            the child is spawned with this argument vector (``shell=False``).
            Used for the local SSH-side process of a remote pytest run so the
            remote command travels as one argument and no local shell re-parses
            it.  ``None`` keeps the historical shell-string behaviour.
        _shell:
            326: whether the child runs through a shell (default ``True``).
        _timeout:
            326: override the wall-clock cap for this invocation (seconds);
            ``None`` uses ``self._timeout_sec``.  The remote pytest flow uses it
            so the configured timeout applies once across preflight + transfer +
            test instead of restarting a fresh budget per step.
        _tail_capture:
            Keep the end of stdout as well as its head when truncating. Remote
            pytest uses this so its final result marker survives noisy output.

        Returns
        -------
        ExecutionResult
            Always returns — subprocess.TimeoutExpired and OSError are caught
            and mapped to the result fields.
        """
        # SIGTERM-1: `_ACTIVE_PROC` is a module-level slot the signal handler
        # reads; `_execute` writes it (right after Popen, cleared in the finally)
        # and must therefore declare it global or the assignments would be local.
        global _ACTIVE_PROC
        # Only a run() cwd that lives under the workspace root is a task
        # workspace; run_raw()'s base_dir (or any override outside it) is not,
        # so run_raw keeps its base_dir-first PYTHONPATH behaviour unchanged.
        try:
            cwd_resolved = cwd.resolve()
            ws_root = self._workspace_root.resolve()
            _workspace = cwd_resolved if (
                cwd_resolved == ws_root or ws_root in cwd_resolved.parents
            ) else None
        except (OSError, RuntimeError):
            _workspace = None
        env = self._build_env(workspace=_workspace)
        # An explicit timeout check: a zero timeout means an immediate timeout, not "no timeout" (0.0 is falsy).
        # 326: _timeout overrides the configured cap for the remote flow, so one budget covers the whole operation.
        if _timeout is not None:
            timeout = _timeout if _timeout > 0 else None
        else:
            timeout = self._timeout_sec if self._timeout_sec > 0 else None
        # The command is redacted only for storing and logging; the real command is what runs (BUGFIX).
        _logged_command = _redact_command(command)

        # REL-1 #1: the output goes to two temporary files, not to pipes. `communicate`
        # buffered the whole of it in memory before `_MAX_OUTPUT_CHARS` was applied, so a
        # runaway `yes` or a print loop in model-written code took the agent down with a
        # MemoryError (or the OOM killer) long before the timeout. A file over
        # `_MAX_OUTPUT_FILE_BYTES` kills the group, so the disk is not filled either.
        out_file = tempfile.TemporaryFile()
        err_file = tempfile.TemporaryFile()
        # SIGTERM-1: the child runs in a session of its own (start_new_session), so a
        # SIGTERM to the --auto process never reaches it, and Python's default SIGTERM
        # disposition would kill the parent outright with the command (the acceptance
        # check, a pytest with workers, minutes long) left running unattended. Install
        # a handler for the Popen/wait window that SIGKILLs the active child's group
        # and then terminates the parent (see _sigterm_handler); restore it in the
        # finally. Windows: `signal.signal(SIGTERM)`'s semantics differ, the child
        # never got `start_new_session` there, and the Ctrl-C / timeout group-kills
        # already cover it — leave the default disposition in place.
        prev_sigterm = None
        if os.name != "nt":
            try:
                prev_sigterm = signal.signal(signal.SIGTERM, _sigterm_handler)
            except ValueError:
                # Not the main thread (the threaded interrupt tests, a library
                # embedding the executor): signal.signal is main-thread-only, and the
                # orphan fix only ever needs the real --auto process anyway.
                prev_sigterm = None
        try:
            # Own session, so a timeout kills the whole group (pytest's xdist workers too), not the shell alone.
            # A shell already running while Popen has not returned would be nobody's to kill:
            # the handler would end the parent and leave the group running (336). A stop
            # signal in that window is held until the child is known, and raised below,
            # inside the `try` that takes the group down.
            with stop_signals_held() as held:
                proc = subprocess.Popen(
                    command if _shell else _argv,
                    shell=_shell,
                    cwd=str(cwd),
                    env=env,
                    # REL-1 #2: never the agent's own stdin — the command could read what the user
                    # types, and one that waits for input waited out the whole timeout.
                    stdin=subprocess.DEVNULL,
                    stdout=out_file,
                    stderr=err_file,
                    start_new_session=os.name != "nt",
                )
                # SIGTERM-1: from here until the group is killed and reaped on every path,
                # the handler knows which child to take down.
                _ACTIVE_PROC = proc
            over_cap = False
            try:
                for signum in dict.fromkeys(held):
                    signal.raise_signal(signum)
                over_cap = _wait_bounded(proc, timeout, (out_file, err_file))
            except subprocess.TimeoutExpired:
                _kill_process_group(proc)
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                raise subprocess.TimeoutExpired(
                    command, timeout, output=_read_capped(out_file), stderr=_read_capped(err_file),
                ) from None
            except BaseException:
                # CC-16 (Part D): Ctrl-C. `subprocess.run` used to `except: process.kill(); raise`
                # for *any* exception, KeyboardInterrupt included, and fix 35 dropped that when it
                # moved the kill into the timeout branch; `start_new_session=True` also takes the
                # child out of the terminal's foreground process group, so a terminal Ctrl-C no
                # longer reaches it either. Nothing then took the interruption's place but the
                # timeout — the command (typically the acceptance check, a `pytest` with workers,
                # minutes long) lived on and kept writing into the worktree the next `--auto` run
                # resets. Kill the whole group, reap it so no zombie is left, and let the
                # exception go on unchanged: a KeyboardInterrupt stays a KeyboardInterrupt.
                _kill_process_group(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                raise
            # REL-RUNTIME follow-up: with the output in files, nothing waits for the shell's
            # children any more, so `sleep 99 & echo ok` returned at once — right — and left the
            # sleep running — wrong: `python app.py & curl …` kept its server on the port and the
            # next task's check failed with "address in use". The group outlives its leader while
            # any member runs, so killing it now ends what the command left behind; a group already
            # empty is a no-op. Before REL-RUNTIME the pipes kept such a command until the timeout,
            # which killed the group too.
            _kill_process_group(proc)
            stdout = (_read_capped_with_tail(out_file) if _tail_capture
                      else _read_capped(out_file))
            stderr = _read_capped(err_file)
            if over_cap:
                stderr += (f"\n... [command killed: its output passed "
                           f"{_MAX_OUTPUT_FILE_BYTES // (1024 * 1024)} MB]")
                logger.warning("_execute: OUTPUT CAP task=%s cmd=%r", task_id, _logged_command)
            return ExecutionResult(
                exit_code = proc.returncode,
                stdout    = stdout,
                stderr    = stderr,
                timed_out = False,
                traceback = _extract_traceback(stderr),
                command   = _logged_command,
                task_id   = task_id,
            )

        except subprocess.TimeoutExpired as exc:
            # The process was killed; collect whatever partial output we have.
            stdout = _truncate(
                (exc.stdout or b"").decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
                _MAX_OUTPUT_CHARS,
            )
            stderr = _truncate(
                (exc.stderr or b"").decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes) else (exc.stderr or ""),
                _MAX_OUTPUT_CHARS,
            )
            logger.warning(
                "_execute: TIMEOUT task=%s cmd=%r timeout=%.1fs",
                task_id, _logged_command, self._timeout_sec,
            )
            return ExecutionResult(
                exit_code = -1,
                stdout    = stdout,
                stderr    = stderr,
                timed_out = True,
                traceback = _extract_traceback(stderr),
                command   = _logged_command,
                task_id   = task_id,
            )

        except OSError as exc:
            # Shell not found, permission error, etc.
            logger.error(
                "_execute: OSError task=%s cmd=%r: %s", task_id, _logged_command, exc
            )
            return ExecutionResult(
                exit_code = -1,
                stdout    = "",
                stderr    = str(exc),
                timed_out = False,
                traceback = "",
                command   = _logged_command,
                task_id   = task_id,
            )
        finally:
            # SIGTERM-1: the Popen/wait window is over — the group was killed and
            # reaped on every path (normal exit, timeout, Ctrl-C, SIGTERM) — so stop
            # tracking the child and put the previous SIGTERM disposition back.
            _ACTIVE_PROC = None
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            out_file.close()
            err_file.close()

    def _build_env(self, *, workspace: Optional[Path] = None) -> dict[str, str]:
        """Return a child-process environment with proxy vars cleared.

        ``PYTHONPATH`` is built so the check imports from the right place:

        * ``run()`` (*workspace* given): the workspace comes first, and the
          source repository never appears on it. An inherited entry that
          points into the source repository is replaced by the same directory
          of the workspace (dropped when the mirror has none), so it cannot
          take precedence over the workspace either.
        * ``run_raw()`` (*workspace* None): ``base_dir`` first, then the
          inherited path — unchanged behaviour.
        """
        env = os.environ.copy()
        for var in _PROXY_SERVER_VARS:
            env.pop(var, None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        # Children run in UTF-8 mode: the Windows default codec cannot decode every byte (PEP 540).
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        entries: list[str] = []
        base_dir_str = str(self._base_dir)
        if workspace is not None:
            # The check imports from the workspace it runs in: the workspace
            # comes first, and the source repository never appears here.
            entries.append(str(workspace))
            existing = env.get("PYTHONPATH", "")
            for entry in existing.split(os.pathsep):
                if not entry:
                    continue
                if not _path_inside(entry, self._base_dir):
                    entries.append(entry)
                    continue
                # An entry into the source (`<repo>/src`) becomes the same directory of the
                # mirror, so a src-layout check still imports the project, from the workspace.
                rel = Path(entry).resolve().relative_to(self._base_dir.resolve())
                mirrored = workspace / rel
                if mirrored.is_dir() and str(mirrored) not in entries:
                    entries.append(str(mirrored))
        else:
            # run_raw(): no workspace — base_dir first, then the inherited path.
            entries.append(base_dir_str)
            existing = env.get("PYTHONPATH", "")
            for entry in existing.split(os.pathsep):
                if entry:
                    entries.append(entry)
        env["PYTHONPATH"] = os.pathsep.join(entries)

        return env

    # ── 326: remote pytest over SSH ───────────────────────────────────────────

    def _remote_preflight(self, workspace: Path, task_id: str, timeout: float) -> "tuple[float, int] | None":
        """Read the remote 1-minute load average and logical CPU count.

        Returns ``(loadavg, nproc)`` on a clean read, or ``None`` on an
        infrastructure failure (SSH unavailable, nonzero exit, unparseable or
        unusable data) — the caller treats ``None`` exactly like an overloaded
        host: local fallback with a diagnostic.

        The preflight runs through :meth:`_execute`, so it uses the same bounded
        capture, process-group cleanup and signal handling as the test process.
        """
        host = self._pytest_remote_host
        if not host:
            return None
        remote_python = self._pytest_remote_python.strip()
        if "/" in remote_python:
            python_check = f"test -x {shlex.quote(remote_python)}"
        else:
            python_check = f"command -v {shlex.quote(remote_python)} >/dev/null 2>&1"
        preflight = f"{python_check} && {_REMOTE_PREFLIGHT_CMD}"
        cmd = f"ssh -T {shlex.quote(host)} {shlex.quote(preflight)}"
        result = self._execute(cmd, cwd=workspace, task_id=task_id, _timeout=timeout)
        if result.timed_out or result.exit_code != 0:
            return None
        lines = [ln.strip() for ln in (result.stdout or "").splitlines() if ln.strip()]
        if len(lines) < 2:
            return None
        try:
            loadavg = float(lines[0])
            nproc = int(lines[1])
        except ValueError:
            return None
        if nproc <= 0:
            return None
        return (loadavg, nproc)

    def _remote_unique_dir(self, task_id: str) -> str:
        """A unique per-invocation remote staging directory under the tmp root.

        Task id alone is not a namespace — multiple contest agents run the same
        ticket concurrently — so a safe run identifier plus a collision-resistant
        suffix (a random hex run id) keeps every invocation in its own directory.
        """
        import uuid as _uuid
        safe = _safe_dir_name(task_id) or "task"
        run_id = f"{safe}_{_uuid.uuid4().hex[:16]}"
        return f"{self._pytest_remote_tmp.rstrip('/')}/{run_id}"

    def _remote_stage(self, workspace: Path, remote_dir: str, task_id: str, timeout: float) -> None:
        """Archive the prepared workspace and transfer + extract it under *remote_dir*.

        Transfers the workspace *contents*, not the original base directory, so
        the executor's mirror filtering and the target-file overlay are preserved
        (the workspace is already the mirror + overlay).  Raises
        :class:`_RemoteInfraError` on any archive/transfer/extraction failure.
        """
        host = self._pytest_remote_host
        stage_timeout = timeout
        if stage_timeout is not None and stage_timeout <= 0:
            raise _RemoteInfraError("remote pytest time budget expired before staging")
        stage_deadline = time.monotonic() + stage_timeout if stage_timeout is not None else None

        def remaining_stage_time() -> "float | None":
            if stage_deadline is None:
                return None
            remaining = stage_deadline - time.monotonic()
            if remaining <= 0:
                raise _RemoteInfraError("remote pytest time budget expired during staging")
            return remaining

        archive_dir = Path(tempfile.mkdtemp(prefix="jan_remote_"))
        archive = archive_dir / "workspace.tar.gz"
        try:
            try:
                proc = subprocess.run(
                    ["tar", "czf", str(archive), "-C", str(workspace), "."],
                    capture_output=True, text=True, stdin=subprocess.DEVNULL,
                    timeout=remaining_stage_time(),
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise _RemoteInfraError(f"archive failed: {exc}") from None
            if proc.returncode != 0:
                raise _RemoteInfraError(
                    f"archive failed (rc={proc.returncode}): "
                    f"{(proc.stderr or proc.stdout).strip()[:500]}"
                )
            # ssh reads the archive from its stdin and pipes it into remote tar.
            remote_cmd = f"mkdir -p {shlex.quote(remote_dir)} && tar xzf - -C {shlex.quote(remote_dir)}"
            ssh_cmd = f"ssh -T {shlex.quote(host)} {shlex.quote(remote_cmd)} < {shlex.quote(str(archive))}"
            result = self._execute(ssh_cmd, cwd=workspace, task_id=task_id,
                                   _timeout=remaining_stage_time())
            if result.timed_out or result.exit_code != 0:
                raise _RemoteInfraError(
                    f"transfer/extract failed (rc={result.exit_code}): "
                    f"{(result.stderr or result.stdout).strip()[:500]}"
                )
        finally:
            shutil.rmtree(archive_dir, ignore_errors=True)

    def _remote_cleanup(self, remote_dir: str, workspace: Path, task_id: str) -> None:
        """Best-effort removal of the unique remote task directory.

        Called on pass, pytest failure, infrastructure failure, timeout and
        interruption; a cleanup that cannot reach the host is logged and
        swallowed — it must never change the run's outcome.
        """
        if not remote_dir or not self._pytest_remote_host:
            return
        baseline_path = f"{remote_dir}{_REMOTE_ARTIFACT_BASELINE}"
        remote_cmd = f"rm -rf {shlex.quote(remote_dir)} {shlex.quote(baseline_path)}"
        cmd = f"ssh -T {shlex.quote(self._pytest_remote_host)} {shlex.quote(remote_cmd)}"
        try:
            self._execute(cmd, cwd=workspace, task_id=task_id, _timeout=_REMOTE_CLEANUP_TIMEOUT)
        except BaseException:  # noqa: BLE001 — best effort, never changes the outcome
            logger.debug("_remote_cleanup: could not remove %s on %s", remote_dir, self._pytest_remote_host)

    def _remote_copy_back_outputs(self, remote_dir: str, workspace: Path,
                                  task_id: str, timeout: "float | None" = None
                                  ) -> "tuple[list[str], list[str], str]":
        """Return the remote worktree diff and artifacts before cleanup.

        A small pre-test manifest lets this collect any changed or newly created
        regular file, including reports under nested folders, without parsing
        pytest arguments or shell redirections. Python and pytest caches are
        excluded. Removed files are also removed locally, matching a local run.
        """
        baseline_path = f"{remote_dir}{_REMOTE_ARTIFACT_BASELINE}"
        remote_cmd = (
            f"cd {shlex.quote(remote_dir)} && "
            f"{shlex.quote(self._pytest_remote_python)} -c "
            f"{shlex.quote(_REMOTE_ARTIFACT_SYNC_SCRIPT)} "
            f"{shlex.quote(baseline_path)} "
            f"{shlex.quote(_REMOTE_ARTIFACT_RESULT)}"
        )
        archive_file = tempfile.TemporaryFile()
        error_file = tempfile.TemporaryFile()
        proc = None
        try:
            proc = subprocess.Popen(
                ["ssh", "-T", self._pytest_remote_host, remote_cmd],
                stdin=subprocess.DEVNULL, stdout=archive_file, stderr=error_file,
                start_new_session=os.name != "nt",
            )
            global _ACTIVE_PROC
            _ACTIVE_PROC = proc
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_process_group(proc)
                proc.wait()
                error_file.seek(0)
                detail = error_file.read(_MAX_OUTPUT_CHARS).decode("utf-8", errors="replace").strip()
                return [], [], f"remote worktree sync exceeded its time budget: {detail[:300]}"
            except BaseException:
                _kill_process_group(proc)
                proc.wait()
                raise
            finally:
                if _ACTIVE_PROC is proc:
                    _ACTIVE_PROC = None
            if proc.returncode != 0:
                error_file.seek(0)
                detail = error_file.read(_MAX_OUTPUT_CHARS).decode("utf-8", errors="replace").strip()
                return [], [], f"could not return remote pytest worktree diff: {detail[:300]}"
            archive_file.seek(0)
            root = workspace.resolve()
            copied: list[str] = []
            deleted: list[str] = []
            with tarfile.open(fileobj=archive_file, mode="r:gz") as archive:
                members = archive.getmembers()
                result_member = next((member for member in members
                                      if member.name == _REMOTE_ARTIFACT_RESULT), None)
                if result_member is None or not result_member.isfile():
                    raise _RemoteInfraError("remote worktree diff has no result manifest")
                result_stream = archive.extractfile(result_member)
                if result_stream is None:
                    raise _RemoteInfraError("remote worktree diff manifest could not be read")
                with result_stream:
                    manifest = json.load(result_stream)
                changed_paths = set(manifest.get("changed", []))
                deleted_paths = set(manifest.get("deleted", []))
                created_dirs = set(manifest.get("created_dirs", []))
                deleted_dirs = set(manifest.get("deleted_dirs", []))
                for member in members:
                    if member is result_member:
                        continue
                    normalized = Path(os.path.normpath(member.name))
                    if (normalized.is_absolute()
                            or any(part in {"..", ""} for part in normalized.parts)
                            or not member.isfile()):
                        raise _RemoteInfraError(
                            f"unsafe changed-file archive entry: {member.name!r}")
                    rel = normalized.as_posix()
                    if rel not in changed_paths:
                        raise _RemoteInfraError(
                            f"unexpected changed-file archive entry: {member.name!r}")
                    destination = workspace / normalized
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    if destination.is_symlink():
                        raise _RemoteInfraError(f"refusing to overwrite symlink: {rel}")
                    try:
                        destination.parent.resolve().relative_to(root)
                    except ValueError:
                        raise _RemoteInfraError(
                            f"changed file escapes the worktree: {rel}") from None
                    source = archive.extractfile(member)
                    if source is None:
                        raise _RemoteInfraError(f"missing archived file: {rel}")
                    with source, destination.open("wb") as output:
                        shutil.copyfileobj(source, output)
                    destination.chmod(member.mode & 0o777)
                    copied.append(rel)
                if set(copied) != changed_paths:
                    raise _RemoteInfraError("changed-file manifest does not match archive")
            for rel in sorted(created_dirs, key=lambda value: (value.count("/"), value)):
                normalized = Path(os.path.normpath(rel))
                if (normalized.is_absolute()
                        or any(part in {"..", ""} for part in normalized.parts)):
                    raise _RemoteInfraError(f"unsafe created-directory path: {rel!r}")
                destination = workspace / normalized
                try:
                    destination.parent.resolve().relative_to(root)
                except ValueError:
                    raise _RemoteInfraError(
                        f"created directory escapes the worktree: {rel}") from None
                if destination.is_symlink():
                    raise _RemoteInfraError(f"refusing to create symlink directory: {rel}")
                destination.mkdir(parents=True, exist_ok=True)
            for rel in sorted(deleted_paths):
                normalized = Path(os.path.normpath(rel))
                if (normalized.is_absolute()
                        or any(part in {"..", ""} for part in normalized.parts)):
                    raise _RemoteInfraError(f"unsafe deleted-file path: {rel!r}")
                destination = workspace / normalized
                try:
                    destination.parent.resolve().relative_to(root)
                except ValueError:
                    raise _RemoteInfraError(f"deleted path escapes the worktree: {rel}") from None
                if destination.is_file() or destination.is_symlink():
                    destination.unlink()
                    parent = destination.parent
                    while parent != workspace:
                        try:
                            parent.rmdir()
                        except OSError:
                            break
                        parent = parent.parent
                deleted.append(rel)
            for rel in sorted(deleted_dirs, key=lambda value: (-value.count("/"), value)):
                normalized = Path(os.path.normpath(rel))
                if (normalized.is_absolute()
                        or any(part in {"..", ""} for part in normalized.parts)):
                    raise _RemoteInfraError(f"unsafe deleted-directory path: {rel!r}")
                destination = workspace / normalized
                try:
                    destination.resolve().relative_to(root)
                except ValueError:
                    raise _RemoteInfraError(
                        f"deleted directory escapes the worktree: {rel}") from None
                if destination.is_dir() and not destination.is_symlink():
                    try:
                        destination.rmdir()
                    except OSError:
                        pass
            logger.info("_remote_copy_back_outputs: task=%s copied %d file(s), removed %d",
                        task_id, len(copied), len(deleted))
            return sorted(copied), sorted(deleted), ""
        except (OSError, ValueError, subprocess.TimeoutExpired, tarfile.TarError,
                _RemoteInfraError) as exc:
            return [], [], f"could not return remote pytest worktree diff: {exc}"
        finally:
            if proc is not None and _ACTIVE_PROC is proc:
                _ACTIVE_PROC = None
            archive_file.close()
            error_file.close()

    def _rewrite_remote_python(self, command: str) -> str:
        """Rewrite the interpreter token of every pytest invocation to the remote Python.

        Only pytest pieces change (the same ``pytest_piece_spans`` the serialiser
        uses), and only the interpreter prefix of each pytest segment: bare
        ``pytest``, ``python -m pytest`` (including a locally rewritten absolute
        interpreter) and pytest inside compound/piped commands all become
        ``<pytest_remote_python> -m pytest`` with their arguments intact.  The
        local ``python_bin`` path never reaches the remote host.  Non-pytest
        pieces are preserved byte for byte.
        """
        if not command or not is_pytest_command(command):
            return command
        remote = self._pytest_remote_python
        spans = pytest_piece_spans(command)
        if not spans:
            return command
        out: list[str] = []
        pos = 0
        for lo, hi in spans:
            out.append(command[pos:lo])
            out.append(self._rewrite_remote_piece(command[lo:hi], remote))
            pos = hi
        out.append(command[pos:])
        return "".join(out)

    def _rewrite_remote_piece(self, piece: str, remote: str) -> str:
        """Rewrite the interpreter token of one pytest command piece.

        ``pytest_piece_spans`` cuts a command line at true command separators
        (``;``, ``|``, newline, non-redirect ``&``), so each piece is a single
        command with only arguments and redirects — a redirect like ``2>&1``
        stays attached to its command.  Only the interpreter token is replaced
        (or ``<remote> -m `` is inserted before a bare ``pytest``); every other
        byte of the piece, redirects and quoted arguments included, is preserved.
        Non-pytest pieces are returned unchanged.
        """
        stripped = piece.lstrip()
        lead = piece[:len(piece) - len(stripped)]
        return lead + self._rewrite_remote_command(stripped, remote)

    def _rewrite_remote_command(self, piece: str, remote: str) -> str:
        """Rewrite the interpreter token of *piece*, a single command, to *remote*."""
        try:
            spans = _word_spans(piece)
        except ValueError:
            return piece
        if not spans:
            return piece
        tokens = [tok for tok, _s, _e in spans]
        # Only a pytest command is rewritten; classification matches the serialiser.
        if pytest_argv_start(tokens) is None:
            return piece
        cmd_idx = _command_word(tokens)
        if cmd_idx >= len(spans):
            return piece
        token, start, end = spans[cmd_idx]
        base = _basename(token.strip("\"'"))
        if base in PYTEST_TOKENS or base in ("pytest.exe", "py.test.exe"):
            # bare `pytest` — insert `<remote> -m ` before it, keep the args.
            return f"{piece[:start]}{remote} -m {piece[start:]}"
        # `<interpreter> [-X dev] -m pytest` — replace the interpreter token only,
        # so `-m pytest`, interpreter flags and everything after stay byte-identical.
        return f"{piece[:start]}{remote}{piece[end:]}"

    def _remote_pytest_command(self, remote_dir: str, command: str,
                               marker: str = _REMOTE_RC_MARKER) -> "tuple[list[str], str]":
        """The SSH argv (and its human-readable shell string) for a remote pytest run.

        The remote command ``cd``s into the extracted workspace, puts the remote
        workspace first on ``PYTHONPATH`` (never a local path), optionally runs
        the activation command, then pytest with the selected remote interpreter.
        A sentinel is echoed afterwards so a valid completed pytest result can be
        told apart from a transport failure. Run the test script under Bash
        ``pipefail`` so ``pytest | tail`` carries pytest's failure, and use an
        ERR trap to retain that failure if later cleanup commands succeed. The
        result is carried in the sentinel, not ssh's (ssh exits 0 because the
        echo succeeds).
        """
        host = self._pytest_remote_host
        rewritten = self._rewrite_remote_python(command)
        # Contest agents commonly prefix a test command with the local
        # DWG2LOOK_PYTHON setting. That path is local process configuration;
        # the remote test must use the separately configured remote Python.
        # Rewrite the assignment only in pytest command pieces, leaving any
        # unrelated shell commands byte-for-byte unchanged.
        rewritten = self._rewrite_remote_python_assignments(command, rewritten)
        cd = f"cd {shlex.quote(remote_dir)}"
        pyenv = f"export PYTHONPATH={shlex.quote(remote_dir)}"
        baseline_path = f"{remote_dir}{_REMOTE_ARTIFACT_BASELINE}"
        if self._pytest_remote_activate:
            body = f"{pyenv}; {self._pytest_remote_activate} && {rewritten}"
        else:
            body = f"{pyenv}; {rewritten}"
        baseline = (
            f"{shlex.quote(self._pytest_remote_python)} -c "
            f"{shlex.quote(_REMOTE_ARTIFACT_BASELINE_SCRIPT)} "
            f"{shlex.quote(baseline_path)}"
        )
        # Commands often append cleanup after pytest (for example ``; git
        # stash pop``). ``$?`` at the end would then report cleanup's status,
        # hiding a failed test. Remember the first failing command while still
        # allowing the rest of the script to run.
        status_var = "__jan_remote_first_failure_rc"
        last_status_var = "__jan_remote_last_status"
        trap = (
            f"trap '__jan_remote_err_rc=$?; "
            f"if [ \"${status_var}\" -eq 0 ]; "
            f"then {status_var}=$__jan_remote_err_rc; fi' ERR"
        )
        run_script = (
            f"{status_var}=0; set -E; {trap}; {body}; "
            f"{last_status_var}=$?; "
            f"if [ \"${status_var}\" -eq 0 ]; "
            f"then {status_var}=${last_status_var}; fi; "
            f"trap - ERR; echo {marker}=${status_var}"
        )
        remote_cmd = (f"{cd} && {baseline} && "
                      f"bash -o pipefail -c {shlex.quote(run_script)}")
        return (["ssh", "-T", host, remote_cmd], f"ssh -T {shlex.quote(host)} {shlex.quote(remote_cmd)}")

    def _rewrite_remote_python_assignments(self, original: str, rewritten: str) -> str:
        """Rewrite real DWG2LOOK_PYTHON assignments without touching arguments.

        The tokenizer is intentionally limited to the shell command forms
        already recognized by ``pytest_piece_spans``. Assignments are changed
        only in a pytest command prefix, or in a standalone ``export`` that
        supplies a later pytest invocation through ``$DWG2LOOK_PYTHON``.
        """
        def pieces(text: str) -> list[tuple[int, int]]:
            ranges = []
            start = 0
            quote = ""
            i = 0
            while i < len(text):
                ch = text[i]
                if quote:
                    if ch == "\\" and quote == '"':
                        i += 1
                    elif ch == quote:
                        quote = ""
                elif ch in "'\"":
                    quote = ch
                elif ch == "\\":
                    i += 1
                elif ch in ";|\n" or (
                    ch == "&"
                    and not text[:i].rstrip().endswith((">", "<"))
                    and text[i + 1:i + 2] != ">"
                ):
                    if text[start:i].strip():
                        ranges.append((start, i))
                    start = i + 1
                i += 1
            if text[start:].strip():
                ranges.append((start, len(text)))
            return ranges

        original_ranges = pieces(original)
        rewritten_ranges = pieces(rewritten)
        if len(original_ranges) != len(rewritten_ranges):
            return rewritten
        original_pytest = set(pytest_piece_spans(original))
        replacements: list[tuple[int, int, str]] = []
        for index, ((olo, ohi), (lo, hi)) in enumerate(zip(original_ranges, rewritten_ranges)):
            piece = rewritten[lo:hi]
            is_pytest = any(olo <= p_lo and p_hi <= ohi for p_lo, p_hi in original_pytest)
            try:
                words = _word_spans(piece)
            except ValueError:
                continue
            tokens = [word for word, _start, _end in words]
            assignment_indices: list[int] = []
            if is_pytest:
                command_index = _command_word(tokens)
                assignment_indices = [i for i, token in enumerate(tokens[:command_index])
                                      if re.match(r"^DWG2LOOK_PYTHON=", token)]
            elif tokens and tokens[0] == "export":
                feeds_pytest = False
                for next_lo, next_hi in original_ranges[index + 1:]:
                    if not any(next_lo <= p_lo and p_hi <= next_hi
                               for p_lo, p_hi in original_pytest):
                        continue
                    try:
                        next_words = [word for word, _start, _end
                                      in _word_spans(original[next_lo:next_hi])]
                    except ValueError:
                        continue
                    next_command = _command_word(next_words)
                    if next_command < len(next_words) and next_words[next_command].strip("\"'") \
                            in {"$DWG2LOOK_PYTHON", "${DWG2LOOK_PYTHON}"}:
                        feeds_pytest = True
                        break
                if feeds_pytest:
                    assignment_indices = [i for i, token in enumerate(tokens[1:], 1)
                                          if re.match(r"^DWG2LOOK_PYTHON=", token)]
            for word_index in assignment_indices:
                _token, word_start, word_end = words[word_index]
                replacements.append((lo + word_start, lo + word_end,
                                     "DWG2LOOK_PYTHON=" + shlex.quote(self._pytest_remote_python)))
        for start, end, value in reversed(replacements):
            rewritten = rewritten[:start] + value + rewritten[end:]
        return rewritten

    def _remote_run_process(self, argv: list, shell_cmd: str, *,
                            cwd: Path, task_id: str, timeout: "float | None",
                            marker: str | None = None) -> ExecutionResult:
        """Run the local SSH-side process for the remote pytest.

        Reuses :meth:`_execute` with ``shell=False`` and the given timeout, so
        the bounded file-based capture, output caps, process-group cleanup,
        ``_ACTIVE_PROC`` tracking and signal/interrupt handling all apply to the
        SSH-side process instead of buffering unbounded SSH output or adding a
        separate signal lifecycle.
        """
        result = self._execute(shell_cmd, cwd=cwd, task_id=task_id,
                               _argv=argv, _shell=False, _timeout=timeout,
                               _tail_capture=True)
        if marker is not None:
            result._remote_marker = marker
        return result

    @staticmethod
    def _remote_result_from_output(result: ExecutionResult) -> "tuple[int, bool]":
        """Return ``(pytest_exit_code, valid)`` parsed from a remote run's output.

        ``valid`` is False when no sentinel is present — the remote pytest did
        not complete (an SSH reset/disconnect, a transport error before a valid
        completed result, a timeout kill), so the caller falls back locally.
        """
        marker = f"{getattr(result, '_remote_marker', _REMOTE_RC_MARKER)}="
        # The wrapper emits its marker at the very end of stdout. Test output
        # may contain the same marker text, so use the last valid stdout line;
        # stderr cannot contain the wrapper's echo and is never authoritative.
        for line in reversed((result.stdout or "").splitlines()):
            line = line.strip()
            if line.startswith(marker):
                code = line[len(marker):].strip()
                if code.isdigit():
                    return (int(code), True)
        return (-1, False)

    @staticmethod
    def _strip_remote_marker(text: str, marker_name: str = _REMOTE_RC_MARKER) -> str:
        """Remove only the final valid wrapper marker, preserving test output."""
        marker = f"{marker_name}="
        lines = (text or "").splitlines()
        for index in range(len(lines) - 1, -1, -1):
            line = lines[index].strip()
            code = line[len(marker):] if line.startswith(marker) else ""
            if code.isdigit():
                del lines[index]
                break
        return "\n".join(lines)

    def _with_remote_diagnostic(self, result: ExecutionResult, message: str,
                                remote: "ExecutionResult | None" = None) -> ExecutionResult:
        """Prepend a prominent remote-failure/fallback diagnostic to *result* output.

        When *remote* is given (a remote attempt that produced output before it
        failed), its stdout/stderr are retained alongside the local fallback's,
        so the final output names the remote failure, keeps the remote
        diagnostic and still reports the local pytest result.
        """
        diag = f"[remote pytest] {message}\n"
        if remote is not None:
            r_out = (remote.stdout or "").strip()
            r_err = (remote.stderr or "").strip()
            if r_out or r_err:
                diag += "--- remote pytest output ---\n"
                if r_out:
                    diag += r_out + "\n"
                if r_err:
                    diag += r_err + "\n"
        result.stdout = diag + result.stdout
        result.stderr = diag + result.stderr
        return result

    def _run_remote_pytest(self, command: str, workspace: Path, task_id: str) -> ExecutionResult:
        """Run *command* (a pytest acceptance command) on the configured SSH hosts.

        RUN-327: normally the configured hosts are tried in the order written.
        Judge callers can opt into preflighting the whole pool and trying
        eligible hosts from lowest to highest load per CPU. A host whose
        preflight reports it overloaded or unavailable is logged and skipped;
        a staging/SSH transport failure before a valid completed
        pytest result cleans that host's unique staging directory and moves on
        to the next host while the shared remote operation budget remains. The
        first host that returns a valid completed pytest marker (pass or fail)
        provides the result and no further host or local run is attempted. If
        every host is skipped, the same pytest command runs once in the
        already-prepared local workspace, with a diagnostic naming the skipped
        hosts. Any infrastructure failure degrades to that single local run and
        never raises into ``run()``.
        """
        hosts = self._pytest_hosts
        if not hosts:
            return self._execute_local_pytest(command, cwd=workspace, task_id=task_id)

        # One timeout budget covers the complete remote operation (preflight +
        # transfer + test) across ALL candidate hosts; it is not restarted per host.
        budget = self._timeout_sec if self._timeout_sec > 0 else None
        deadline = time.monotonic() + budget if budget is not None else None

        def remaining_budget() -> "float | None":
            if deadline is None:
                return None
            return max(0.0, deadline - time.monotonic())

        skipped: list[tuple[str, str]] = []
        preflights: list[dict] = []
        last_remote: "ExecutionResult | None" = None
        candidates = [(host, None) for host in hosts]
        if self._pytest_remote_least_loaded:
            eligible = []
            for index, host in enumerate(hosts):
                label = host.alias or host.host or "remote host"
                left = remaining_budget()
                if left is not None and left <= 0:
                    reason = "remote operation budget expired before this host was preflighted"
                    check = self._record_remote_preflight(host, None, reason)
                else:
                    check = self._preflight_remote_host(
                        host, workspace, task_id, remaining_budget)
                    reason = check["reason"]
                preflights.append(check)
                if reason:
                    skipped.append((label, reason))
                else:
                    # Stable sorting preserves config order for equal load.
                    eligible.append((check["load_per_cpu"], index, host, check))
            candidates = [(host, check) for _ratio, _index, host, check in sorted(eligible)]
            if candidates:
                logger.info(
                    "_run_remote_pytest: least-loaded host order: %s",
                    ", ".join(f"{host.alias or host.host} ({check['load_per_cpu']:.2f}/CPU)"
                              for host, check in candidates),
                )

        for host, preflight_check in candidates:
            label = host.alias or host.host or "remote host"
            left = remaining_budget()
            if left is not None and left <= 0:
                if not any(alias == label for alias, _reason in skipped):
                    skipped.append((label, "remote operation budget expired before this host was tried"))
                break
            decision, value, attempt = self._try_remote_host(
                command, workspace, task_id, host, remaining_budget,
                preflight_check=preflight_check)
            # Keep checks for successful, overloaded, and unavailable hosts so
            # both remote results and local fallbacks show the full decision path.
            if not self._pytest_remote_least_loaded:
                host_preflights = getattr(self, "_last_remote_preflight", [])
                preflights.extend(host_preflights)
            if decision == "done":
                value._remote_preflight = preflights
                value._remote_skipped = list(skipped)
                return value
            skipped.append((label, value))
            if attempt is not None and (attempt.stdout or attempt.stderr):
                last_remote = attempt

        # Every configured host was skipped — run locally once and say which
        # candidates were skipped and why.
        detail = "; ".join(f"{alias}: {reason}" for alias, reason in skipped)
        left = remaining_budget()
        if left is not None and left <= 0:
            logger.info("_run_remote_pytest: budget exhausted before local fallback (%s)", detail)
            result = ExecutionResult(exit_code=124, timed_out=True, task_id=task_id,
                                     command=_redact_command(command),
                                     stderr="pytest operation budget exhausted before local fallback")
            fallback_note = "pytest operation budget exhausted; local fallback not started"
        else:
            logger.info(
                "_run_remote_pytest: no remote host completed the run (%s) — running pytest locally",
                detail,
            )
            result = self._execute_local_pytest(command, cwd=workspace, task_id=task_id,
                                                _timeout=left)
            fallback_note = "pytest retried locally"
        result = self._with_remote_diagnostic(
            result, f"remote pytest hosts unavailable ({detail}); {fallback_note}",
            remote=last_remote,
        )
        result._remote_skipped = list(skipped)
        result._remote_preflight = preflights
        result._remote_copied = []
        result._remote_deleted = []
        result._remote_artifact_error = ""
        return result

    def _preflight_remote_host(self, host, workspace: Path, task_id: str,
                               remaining_budget: Callable) -> dict:
        """Probe one host and return its load decision without staging it."""
        self._use_host(host)
        label = host.alias or host.host or "remote host"
        timeout = remaining_budget()
        if timeout is not None and timeout <= 0:
            reason = "remote operation budget expired before staging load check"
            load = None
        else:
            try:
                load = self._remote_preflight(workspace, task_id, timeout)
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                logger.warning("_run_remote_pytest: %s staging preflight failed: %s", label, exc)
                load = None
            if load is None:
                reason = "SSH preflight failed or returned unusable load data"
            else:
                loadavg, nproc = load
                ratio = loadavg / nproc if nproc > 0 else None
                if ratio is None:
                    reason = "SSH preflight returned unusable load data"
                elif ratio > host.max_load_per_cpu:
                    reason = (f"remote host overloaded before staging (load {loadavg:.2f} / "
                              f"{nproc} CPUs = {ratio:.2f} > {host.max_load_per_cpu:.2f})")
                else:
                    reason = ""
        return self._record_remote_preflight(host, load, reason)

    @staticmethod
    def _record_remote_preflight(host, load, reason: str) -> dict:
        label = host.alias or host.host or "remote host"
        check = {
            "phase": "staging",
            "host": label,
            "destination": host.host,
            "python": host.remote_python,
            "python_check": "passed" if load is not None else "unverified",
            "load_1m": load[0] if load is not None else None,
            "logical_cpus": load[1] if load is not None else None,
            "load_per_cpu": (load[0] / load[1]) if load is not None and load[1] > 0 else None,
            "limit": host.max_load_per_cpu,
            "decision": "use" if not reason else "skip",
            "reason": reason,
        }
        if load is None:
            logger.info("_run_remote_pytest: %s staging preflight: Python %r/load unavailable; %s",
                        label, host.remote_python, reason)
        else:
            logger.info(
                "_run_remote_pytest: %s staging preflight: Python %r executable; "
                "load %.2f / %d CPUs = %.2f per CPU (limit %.2f) — %s",
                label, host.remote_python, load[0], load[1], check["load_per_cpu"],
                host.max_load_per_cpu, "eligible" if not reason else f"skipping ({reason})",
            )
        return check

    def _try_remote_host(self, command: str, workspace: Path, task_id: str, host,
                         remaining_budget: Callable, *,
                         preflight_check: dict | None = None) -> "tuple[str, str | ExecutionResult, ExecutionResult | None]":
        """Run *command* on one configured SSH host (RUN-327).

        Returns ``("done", ExecutionResult, None)`` when the host returned a
        valid completed pytest marker (pass or fail) — the caller accepts the
        result and stops trying hosts. Returns
        ``("skip", reason, remote_result_or_None)`` when the host is overloaded,
        unavailable, or failed before a valid marker, so the caller tries the
        next host (or falls back locally after the last one); *remote_result*
        carries the failed remote attempt's output, if any, for the final
        diagnostic. *remaining_budget* is the shared remote operation budget,
        called once per phase so no host gets a fresh budget.
        """
        self._use_host(host)
        label = host.alias or host.host or "remote host"
        # Balanced judge runs preflighted every host before dispatch. Ordinary
        # remote pytest keeps its current one-host-at-a-time failover behavior.
        preflights = []
        self._last_remote_preflight = preflights
        if preflight_check is None:
            check = self._preflight_remote_host(host, workspace, task_id, remaining_budget)
            preflights.append(check)
        else:
            check = preflight_check
        if check["decision"] != "use":
            return ("skip", check["reason"], None)

        # 2. Unique per-invocation remote staging directory on this host.
        remote_dir = self._remote_unique_dir(task_id)
        local_worktree = str(Path(workspace).resolve())
        worktree_path = re.compile(
            rf"(?<![A-Za-z0-9._/-]){re.escape(local_worktree)}"
            rf"(?=$|/|[\s;|&<>'\"`])"
        )
        remote_command = worktree_path.sub(lambda _match: remote_dir, command)

        # 3. Archive / transfer / extract the prepared workspace.
        try:
            self._remote_stage(workspace, remote_dir, task_id,
                               timeout=remaining_budget())
        except KeyboardInterrupt:
            self._remote_cleanup(remote_dir, workspace, task_id)
            raise
        except _RemoteInfraError as exc:
            logger.warning("_run_remote_pytest: %s staging failed: %s", label, exc)
            self._remote_cleanup(remote_dir, workspace, task_id)
            return ("skip", f"remote staging failed: {exc}", None)
        except BaseException:
            self._remote_cleanup(remote_dir, workspace, task_id)
            raise

        # 4. Run pytest on the remote host.
        # Agents often spell out `cd <local worktree> && ...` in a Bash test
        # command. The staged remote tree has a unique /tmp path; rewrite paths
        # rooted in this worktree while preserving sibling paths with a shared
        # textual prefix.
        run_marker = f"{_REMOTE_RC_MARKER}_{secrets.token_hex(16)}"
        argv, shell_cmd = self._remote_pytest_command(remote_dir, remote_command, run_marker)
        run_timeout = remaining_budget()
        if run_timeout is not None and run_timeout <= 0:
            result = ExecutionResult(exit_code=-1, timed_out=True, task_id=task_id,
                                     stderr="remote pytest time budget expired before execution")
        else:
            try:
                run_started = time.monotonic()
                result = self._remote_run_process(argv, shell_cmd, cwd=workspace,
                                                  task_id=task_id, timeout=run_timeout,
                                                  marker=run_marker)
            except BaseException:
                self._remote_cleanup(remote_dir, workspace, task_id)
                raise

        # 5. Interpret the remote outcome.
        result_marker = getattr(result, "_remote_marker", _REMOTE_RC_MARKER)
        rc, valid = self._remote_result_from_output(result)
        if result.timed_out:
            # A remote infrastructure timeout: no valid completed pytest result.
            self._remote_cleanup(remote_dir, workspace, task_id)
            logger.warning("_run_remote_pytest: %s remote pytest timed out", label)
            return ("skip", "remote pytest timed out", result)
        if not valid:
            self._remote_cleanup(remote_dir, workspace, task_id)
            logger.warning("_run_remote_pytest: %s remote pytest did not complete (rc=%s)",
                           label, result.exit_code)
            return ("skip",
                    f"remote pytest failed before a valid result (rc={result.exit_code})",
                    result)
        log_pytest_elapsed(logger, label, time.monotonic() - run_started, rc)
        # A valid completed pytest result (pass or fail) — cleanup, no retry.
        try:
            copied, deleted, copy_error = self._remote_copy_back_outputs(
                remote_dir, workspace, task_id, timeout=remaining_budget())
        except BaseException:
            self._remote_cleanup(remote_dir, workspace, task_id)
            raise
        if copied or deleted:
            sync_note = (f"[remote pytest workspace sync] returned {len(copied)} changed/created "
                         f"file(s) and removed {len(deleted)} deleted file(s)")
            if copied:
                sync_note += ": " + ", ".join(copied)
            if deleted:
                sync_note += "; deleted: " + ", ".join(deleted)
            result.stdout = sync_note + "\n" + (result.stdout or "")
        if copy_error:
            result.stderr = ((result.stderr or "") + "\n[remote pytest artifact warning] "
                             + copy_error).strip()
        self._remote_cleanup(remote_dir, workspace, task_id)
        result.exit_code = rc
        result.timed_out = False
        result.stdout = self._strip_remote_marker(result.stdout, result_marker)
        result.traceback = _extract_traceback(result.stderr)
        result.command = _redact_command(command)
        result._remote_host_label = label
        result._remote_preflight = preflights
        result._remote_copied = list(copied)
        result._remote_deleted = list(deleted)
        result._remote_artifact_error = copy_error
        logger.info("_run_remote_pytest: %s remote pytest rc=%s", label, rc)
        return ("done", result, None)

    def _use_host(self, host: RemotePytestHost) -> None:
        """Point the remote pytest scalar settings at *host* for one candidate.

        RUN-327: each candidate uses its own host, Python, activation command,
        temp path and load threshold; setting the scalars here means one
        candidate's settings never leak into the next one's command.
        """
        self._pytest_remote_host = host.host
        self._pytest_remote_tmp = host.remote_tmp
        self._pytest_remote_max_load_per_cpu = host.max_load_per_cpu
        self._pytest_remote_python = host.remote_python
        self._pytest_remote_activate = host.remote_activate


# Helpers

def _safe_dir_name(name: str) -> str:
    """Strip path-traversal characters from *name* before use as a directory component.
    Keeps only alphanumeric chars, hyphens, and underscores so a task id
    like ``"../../evil"`` cannot escape the workspace root.

    BUGFIX: this used to be a second, independent copy of the same
    sanitisation logic as ``tools.auto.utils.safe_filename_component`` — same
    regex, same ``.strip("_") or "task"`` fallback — and it duplicated that
    function's exact defect too: characters were sanitised but length never
    was.  A long task id (a verbose LLM-generated id, or any id chained
    through several ``BUG-FIX-`` generations before that cascade was
    canonicalised) produced a workspace directory name over the 255-byte
    NAME_MAX and crashed with the very same error that started this whole
    round of hardening::

        OSError: [Errno 36] File name too long

    Delegating to the already-hardened, already-tested function closes this
    copy of the bug and — just as importantly — means the two can no longer
    drift: a future fix to one sanitiser reaching only one of two call sites
    is exactly how this gap opened in the first place.
    """
    from tools.auto.utils import safe_filename_component
    return safe_filename_component(name)


def _word_spans(text: str) -> list[tuple[str, int, int]]:
    """``(word, start, end)`` for every shell word of *text* (326).

    Splits on unquoted whitespace, honoring single/double quotes and backslash
    escapes, and records each word's character span so a caller can splice a
    replacement back in without re-tokenizing the rest of the command (which
    would mangle a redirect like ``2>&1``).  Quotes are left in the word text
    exactly as written, so the span slices reconstruct the original verbatim.
    Raises ``ValueError`` on unterminated quoting, like ``shlex.split``.
    """
    spans: list[tuple[str, int, int]] = []
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        quote = ""
        while i < n:
            ch = text[i]
            if quote:
                if ch == "\\" and quote == '"':
                    i += 1
                elif ch == quote:
                    quote = ""
                i += 1
            elif ch in "'\"":
                quote = ch
                i += 1
            elif ch == "\\":
                i += 2
            elif ch.isspace():
                break
            else:
                i += 1
        if quote:
            raise ValueError(f"unterminated quote in {text!r}")
        spans.append((text[start:i], start, i))
    return spans


def _truncate(text: str, max_chars: int) -> str:
    """Return *text* truncated to *max_chars*, appending a notice if cut."""
    if len(text) <= max_chars:
        return text
    notice = f"\n... [truncated — {len(text) - max_chars} chars omitted]"
    return text[:max_chars] + notice


def _path_inside(path_str: str, base_dir: Path) -> bool:
    """True when *path_str* resolves to *base_dir* or somewhere beneath it.

    A missing path still resolves (non-strict), so an inherited PYTHONPATH
    entry that names a directory the repo no longer has is still recognised
    and kept off the child's path.
    """
    try:
        Path(path_str).resolve().relative_to(base_dir.resolve())
        return True
    except ValueError:
        return False


def _wait_bounded(proc: "subprocess.Popen", timeout: "float | None", files) -> bool:
    """Wait for *proc* like ``communicate(timeout)``; ``True`` when it was killed for output size.

    The command writes to *files* (REL-1 #1), so ``communicate`` only waits. It is called in
    short slices so the files can be measured in between; ``TimeoutExpired`` leaves on the
    caller's own deadline, and any other exception (Ctrl-C) leaves unchanged, as before.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        step = _OUTPUT_POLL_SEC
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            step = min(step, left)
        try:
            proc.communicate(timeout=step)
            # A very fast writer can exceed the cap and exit (for example after
            # the temporary filesystem runs out of space) before communicate's
            # timeout fires. Classify that output as capped too; otherwise the
            # caller loses the reason and the runaway-output regression fails.
            return any(os.fstat(f.fileno()).st_size > _MAX_OUTPUT_FILE_BYTES
                       for f in files)
        except subprocess.TimeoutExpired:
            pass
        if any(os.fstat(f.fileno()).st_size > _MAX_OUTPUT_FILE_BYTES for f in files):
            _kill_process_group(proc)
            proc.wait()
            return True


def _read_capped(f) -> str:
    """The text of the output file *f*, cut to `_MAX_OUTPUT_CHARS` the way `_truncate` cuts it.

    Decoded as UTF-8 with replacement and universal newlines — what ``text=True`` gave the
    pipes. Only the head is read (four bytes a character at most), so a huge file is never
    loaded whole; the omitted count is then in bytes, and says so.
    """
    import io
    size = os.fstat(f.fileno()).st_size
    f.seek(0)
    head_bytes = _MAX_OUTPUT_CHARS * 4
    raw = f.read(head_bytes + 1)
    text = io.TextIOWrapper(io.BytesIO(raw[:head_bytes]), encoding="utf-8", errors="replace").read()
    if size <= head_bytes:
        return _truncate(text, _MAX_OUTPUT_CHARS)
    return (text[:_MAX_OUTPUT_CHARS]
            + f"\n... [truncated — about {size - len(text[:_MAX_OUTPUT_CHARS].encode('utf-8'))} bytes omitted]")


def _read_capped_with_tail(f) -> str:
    """Keep both ends of a truncated output file, including its final marker."""
    import io

    size = os.fstat(f.fileno()).st_size
    f.seek(0)
    if size <= _MAX_OUTPUT_CHARS * 4:
        text = io.TextIOWrapper(io.BytesIO(f.read()), encoding="utf-8", errors="replace").read()
        if len(text) <= _MAX_OUTPUT_CHARS:
            return text
    else:
        text = ""

    half = _MAX_OUTPUT_CHARS // 2
    chunk_bytes = half * 4
    f.seek(0)
    head = io.TextIOWrapper(io.BytesIO(f.read(chunk_bytes)),
                            encoding="utf-8", errors="replace").read()[:half]
    tail_start = max(0, size - chunk_bytes)
    f.seek(tail_start)
    tail = io.TextIOWrapper(io.BytesIO(f.read()),
                            encoding="utf-8", errors="replace").read()[-half:]
    omitted = max(0, size - len(head.encode("utf-8")) - len(tail.encode("utf-8")))
    return (head + f"\n... [truncated — about {omitted} bytes omitted] ...\n" + tail)


def _kill_process_group(proc: "subprocess.Popen") -> None:
    """SIGKILL the command's whole process group — the shell fix 35 started in a session of
    its own *and every grandchild it spawned* — then the process itself where there is no
    group (`os.name == "nt"`, which never got `start_new_session`). Killing the shell alone
    is what let `pytest` and its xdist workers outlive a timeout.

    CC-16 (Part D): the `OSError` guards are the fail-open half — a child that already
    exited (or a group already gone) makes `killpg`/`kill` raise `ProcessLookupError`, and
    that must not turn an interruption into a second, unrelated failure. `reap` is left to
    the caller (`communicate` on the timeout path, so it can still return the partial
    output; `wait` on the interruption path)."""
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


# SIGTERM-1: the child `_execute` is currently running, or None outside its
# Popen/wait window. The SIGTERM handler reads it: a signal that arrives while a
# child is mid-flight must take that child's whole group down, not only kill the
# parent — the orphan this fix exists for.
_ACTIVE_PROC: subprocess.Popen | None = None


def _sigterm_handler(signum: int, frame) -> None:
    """SIGTERM-1: kill the running child's group, then let the parent die.

    ``start_new_session=True`` (fix 35) puts the child and its whole tree in a
    session of their own, so a SIGTERM to the ``--auto`` process never reaches
    them — and Python's default SIGTERM disposition kills the parent outright,
    with no exception for ``_execute``'s ``except BaseException`` reaper (the
    Ctrl-C path) to run. The command (typically the acceptance check, a
    ``pytest`` with workers, minutes long) then runs to completion unattended.

    Kill the active child's group, then raise ``SystemExit(128 + signum)`` so
    the parent still dies (the killer expects it) and — when the signal lands
    inside the wait block — ``_execute``'s ``except BaseException`` reaper runs
    ``wait()`` on the already-killed process instead of leaving a zombie.
    Outside the Popen/wait window ``_ACTIVE_PROC`` is ``None``: there is
    nothing to kill, and the parent still terminates.
    """
    proc = _ACTIVE_PROC
    if proc is not None:
        _kill_process_group(proc)
    raise SystemExit(128 + signum)


def _pytest_addopts(root: Path) -> list:
    """The ``addopts`` tokens of the config file pytest uses: ``pytest.ini`` always, the others only with their
    pytest section (a ``pyproject.toml`` without one hid a ``tox.ini``'s), continuation lines included."""
    import configparser
    sections = {"pytest.ini": "pytest", ".pytest.ini": "pytest", "tox.ini": "pytest", "setup.cfg": "tool:pytest"}
    for name in _PYTEST_CONFIG_FILES:
        try:
            text = (root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if name in ("pytest.toml", ".pytest.toml"):   # pytest 9: always this file, its own [pytest] table
            return (_toml_addopts(text, ("pytest",)) or "").split()
        if name == "pyproject.toml":
            value = _toml_addopts(text)
            if value is None:
                continue
            return value.split()
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            parser.read_string(text)
        except configparser.Error:
            parser = None
        if parser is None or not parser.has_section(sections[name]):
            if name in ("pytest.ini", ".pytest.ini"):
                return []
            continue
        return parser.get(sections[name], "addopts", fallback="").split()
    return []


def _toml_addopts(text: str, keys: tuple = ("tool", "pytest", "ini_options")) -> "str | None":
    """``[tool.pytest.ini_options] addopts`` of a pyproject.toml (``[pytest]`` of a pytest.toml with
    *keys*), a list joined; None without the table."""
    try:
        import tomllib
    except ImportError:              # 3.10: the table and its addopts by hand
        head = re.escape("[" + ".".join(keys) + "]")
        m = re.search(rf"(?ms)^{head}[ \t]*$(.*?)(?=^\[|\Z)", text)
        if not m:
            return None
        a = re.search(r"(?ms)^addopts[ \t]*=[ \t]*(\[.*?\]|[^\n]*)", m.group(1))
        return re.sub(r"[\[\],\"']", " ", a.group(1)) if a else ""
    try:
        table = tomllib.loads(text)
        for key in keys:
            table = table.get(key)
    except (tomllib.TOMLDecodeError, AttributeError):
        return None
    if not isinstance(table, dict):
        return None
    value = table.get("addopts", "")
    return " ".join(map(str, value)) if isinstance(value, list) else str(value)


def pytest_config_requests_pool(base_dir: "str | Path") -> bool:
    """True when *base_dir*'s pytest ``addopts`` (or ``PYTEST_ADDOPTS``) name an xdist flag (RUN-3).

    Reads the first config file pytest would use (``pytest.ini`` >
    ``pyproject.toml`` > ``tox.ini`` > ``setup.cfg``) and answers from that
    file alone — pytest does not merge a second one, and consulting it would
    report a pool pytest never starts. Parsing is deliberately loose: the
    question is only "does this project start an xdist pool". Unreadable
    files are skipped, never raised on — this runs before every acceptance
    check and must not be the reason one fails.
    """
    tokens = _pytest_addopts(Path(base_dir))
    tokens += os.environ.get("PYTEST_ADDOPTS", "").split()
    return any(is_xdist_flag(t) for t in tokens)


# HARDEN-19 C: the value of a secret-bearing flag, one class for `-p`, `-a`, `--password=`,
# `--token=` and the rest. A quoted word is one value whatever is inside the quotes, so
# `'my secret'` is the password and not `'my` followed by a bare `secret'`; and a quote
# need not be closed, since `-p'my secret` at the end of a line is still the password and
# stopping at the space would have put its second word in the log. `\S*` rather than `\S+`
# so a bare `-p` with no value matches at all — the judges below refuse an empty value.
# It is a capturing group: the callers number their groups against it.
_SECRET_VALUE_RE = r"('[^'\n]*'?|\"[^\"\n]*\"?|\S*)"


# Matches a likely-secret CLI option followed by a single-token value; the option name stays visible for debugging.
#
# HARDEN-19 C: the value is the shared `_SECRET_VALUE_RE` — a single-quoted word, a
# double-quoted word, or a run of non-space characters — so `--password='my secret'` is one
# value, not two. The empty alternative of that class is why the replacement below keeps the
# match as it stood when nothing followed the option.
_SECRET_OPT_RE = re.compile(
    r"(--(?:api[-_]?key|token|secret|password|passwd|pass|pwd|auth|"
    r"access[-_]?key|client[-_]?secret|private[-_]?key))"
    r"([=:]\s*|\s+)"
    + _SECRET_VALUE_RE
)

# AUDIT3-C14 (#51): any long option whose NAME is a credential, value after a space —
# `--auth-token V`, `--access-token V`, `--github-token V`, `--db-password V`,
# `gpg --passphrase V`. The fixed list above names eleven options; the `=` form is
# already read by name. A switch (`--no-token-check`) and a value that is another
# flag are left alone.
_SECRET_LONG_SPACE_RE = re.compile(
    r"(?<![^\s\"'])(--([A-Za-z][A-Za-z0-9_-]*))([^\S\n]+)(?![-<>|&;])" + _SECRET_VALUE_RE
)
_SWITCH_PREFIXES = ("no-", "skip-", "disable-", "enable-", "with-", "without-", "allow-")

# REL-2: an authorization option's value is two words, scheme then credential —
# `--authorization Bearer T`, `--auth Basic B64`, `--authorization "Bearer T"`. The one-word
# rules above hid `Basic` (not a secret) and left the credential, and `--authorization` was
# no credential name at all. Run first, so the scheme and the word after it go together.
_SECRET_AUTH_SCHEME_OPT_RE = re.compile(
    r"(?<![^\s\"'])(--(?:proxy-)?auth(?:orization)?)([=:][^\S\n]*|[^\S\n]+)"
    r"([\"']?)(?i:bearer|basic|token|digest|negotiate)[^\S\n]+[^\s\"']+\3"
)


def _option_names_a_credential(name: str) -> bool:
    low = name.lower()
    if low.startswith(_SWITCH_PREFIXES):
        return False
    if low.endswith(("-stdin", "-file", "-path", "-env", "-dir", "_file", "_path")):
        return False    # `--password-stdin`, `--token-file p`: no secret on the line
    if "passphrase" in low:
        return True
    if low in ("authorization", "proxy-authorization"):
        return True     # REL-2: `--authorization T` carries the token itself
    return not _name_is_not_a_credential(low.replace("-", "_").upper())


# Authorization values are two words (Bearer token); matched up to the next quote or flag so the token is hidden too.
# Run before `_SECRET_HEADER_RE`: that one takes a single token, which would have left the token behind the `Bearer`.
_SECRET_AUTH_RE = re.compile(
    r"(Authorization)([=:]\s*|\s+)([^\"'\n]+?)(?=\s+--|[\"'\n]|$)"
)

# HARDEN-12 D: a credential-named HTTP header anywhere in the command, `x-api-key: v`,
# `X-API-KEY: v`, `x-token: v`. The name must carry a credential word, so
# `Accept: application/json` and `Content-Type: application/json` stay. The value is one
# token — a header's value is a single word, and running it to the end of the line would
# have swallowed the rest of the command (`x-api-key: v pytest -q` became
# `x-api-key: [REDACTED]`). `Authorization` keeps its own rule: its value is two words,
# `Bearer sk-...`, and it is run first so the token behind the word is hidden too.
# The credential word is a whole part of the name and the separator is not half of a `::`, so a
# pytest node id (`test_tokenizer.py::TestTokenizer::test_split`) and `TOKENIZERS_PARALLELISM` stay.
_SECRET_HEADER_RE = re.compile(
    r"(?i)((?<![A-Za-z0-9_])(?:[A-Za-z0-9]+[-_])*(?:api[-_]?key|apikey|token|secret|password|passwd|key)"
    r"(?:[-_][A-Za-z0-9]+)*)([=:])(?!:)(\s*)([^\s\"'\n]+)(?=[\s\"'\n]|$)"
)

# HARDEN-12 D: `NAME=value` handing a key to a command, where NAME names a credential.
# It may sit only at the start of a command, or right after a `;`, `&&`, `||` or `|` —
# a `NAME=value` mid-argument is a coincidence (`grep foo=bar file.txt`) and stays.
#
# HARDEN-19 B: the name is not restricted to one that carries a credential word as a whole
# part — `PGPASSWORD`, `GITHUBTOKEN`, `NGROK_AUTHTOKEN` and `DBPASSWORD` name credentials
# too, and CC review fix 40's rule is what threw them away. The pattern takes any name and
# asks `_name_is_a_credential`, the same helper the mask uses: `MAX_TOKENS=100`,
# `TOKENIZER=bert`, `KEYBOARD=us` and `FOO=bar` are not credentials and stay as written.
_SECRET_ENV_ASSIGN_RE = re.compile(
    r"(?i)(^|[;|&])(\s*)((?:export\s+|env\s+)?)"
    r"([A-Za-z_][A-Za-z0-9_.-]*)=(\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s;|&]+)"
)

# HARDEN-19 B: a `NAME=value` that is not at the start of a command and cannot be, where
# NAME is a delimited path and names a credential — npm's
# `//registry.npmjs.org/:_authToken=…` and git's `config token.secret=…`. The anchored rule
# above does not reach a name mid-argument, and the last component is the credential's
# (`_authToken`), so the name is wide and `_name_is_a_credential` decides. A single
# component is not matched here: `grep foo=bar file.txt` is the coincidence the anchor
# exists for. The lookbehind keeps an option's own name out — `--api-key=…` is
# `_SECRET_OPT_RE`'s, and the `-` or the word before it says so.
_SECRET_PATH_ASSIGN_RE = re.compile(
    r"(?i)(?<![\w-])([A-Za-z0-9_][A-Za-z0-9_.:/*-]*[_.:/*-][A-Za-z0-9_-]+)="
    r"(\s*)"
    r"(\"[^\"]*\"|'[^']*'|[^\s;|&]+)"
)

# HARDEN-19 B: npm's other spelling, `npm config set <name> <value>` with a space for the
# `=`: `npm config set //registry.npmjs.org/:_authToken ghp_…`. The name is the one word
# before the value, so the name rule decides; `npm config set registry https://…` stays.
_NPM_CONFIG_SET_RE = re.compile(r"(?i)(\bnpm\s+config\s+set\s+)([^\s=]+)(\s+)(\S+)")

# HARDEN-12 D: `user:pass@` in a URL, only the password. The scheme is any
# `name://`, the user is kept, and a URL without a password is left byte for byte. The
# user may be empty: `redis://:password@host` names no user at all (HARDEN-15 C).
_SECRET_URL_USERINFO_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9+.-]*://[^\s:/@]*:)([^@\s/]+)(@)"   # a `/` ends the authority: `host:443/@scope` is a port
)

# HARDEN-12 D: `-u user:pass`. The colon is the tell, so `-u someflag` is a flag value,
# not a credential, and `grep -u` / `ls -u` are left alone. A colon that opens a URL
# (`-u redis://:pw@host`) is not one: the URL's password is the URL rule's, and this one
# would have rewritten `redis://` to `redis:` (HARDEN-15 C).
_SECRET_USER_OPT_RE = re.compile(
    r"""(\s(?:-u|--user)(?:\s+|=))([^\s:'"]+):(?!//)([^\s'"]+)"""
)

# v13 (CMD-1): `-u 'user:pass word'`: the whole argument is one shell-quoted word, so its password may hold
# spaces. Matched as one unit; the closing quote is the one that opened the word.
#
# HARDEN-19 C: the user may hold a space too (`-u "a b:c d"`), and the closing quote need
# not be there — `-u 'admin:my secret` at the end of a line is still a password, and the
# pass runs to the end of the line rather than leaving half of it behind.
_SECRET_USER_QUOTED_RE = re.compile(
    r"""(\s(?:-u|--user)(?:\s+|=)(['"]))([^'"\n]*?):([^'"\n]*)(\2)?"""
)

# `-p value` / `-pvalue` is a password only for the commands that take one. `ls -p`,
# `grep -p pat`, `pytest -p no:cacheprovider` and `docker run -p 8080:80` are unrelated
# flags and stay as they are (HARDEN-12 D).
_PASSWORD_OPT_COMMANDS = frozenset({
    "mysql", "mysqldump", "mariadb", "mariadb-dump", "redis-cli", "sshpass", "htpasswd",
})
_PASSWORD_OPT_RE = re.compile(r"""(?<![\w-])(-p)([ \t]*)(""" + _SECRET_VALUE_RE + r""")""")
# HARDEN-15 C: MySQL reads the password attached to `-p` and nothing else — `-p` on its
# own is the prompt flag, so the next word is the database (`mysql -p mydb`). The family,
# not the single name, since mysqldump takes the same flag.
_MYSQL_FAMILY_COMMANDS = frozenset({"mysql", "mysqldump", "mariadb", "mariadb-dump"})
# A database name, not a password: letters and `_`, nothing else. A password always
# carries a digit or an upper-case letter, because a database is named after a word and a
# password is not (`mysql -p mydb` vs `mysql -p secretpass1234 db`) (HARDEN-15 C).
_DATABASE_NAME_RE = re.compile(r"[a-z_]+")
# HARDEN-15 C: redis-cli's own `-a <password>`. `-a` is `--all` in almost every other tool
# (`ls -a`, `grep -a`, `sort -a`), so only redis-cli's is looked at. Its `--pass` is a
# long option and is caught by `_SECRET_OPT_RE`.
_REDIS_CLI_PASSWORD_RE = re.compile(r"""(?<![\w-])(-a)([ \t]*)(""" + _SECRET_VALUE_RE + r""")""")
# HARDEN-15 C: `aws configure set <name> <value>` writes the named credential into
# ~/.aws/credentials. The name names it, so the value is the secret.
_AWS_CONFIGURE_SET_RE = re.compile(r"(?<![\w-])(set)\s+(\S+)\s+(\S+)")
#: A word that names a credential, for `aws configure set`'s name.
_SECRET_NAME_RE = re.compile(r"(?i)secret|key|token")
#: The wrappers the real program sits behind, and the leading `NAME=value` assignments that
#: are the thing being redacted, never the program.
_WRAPPER_COMMANDS = frozenset({"sudo", "nohup", "env", "xargs"})
_ENV_ASSIGN_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
#: Splits a command into its sub-commands, so each one's program decides for itself.
_COMMAND_SPLIT_RE = re.compile(r";|&&|\|\||[|]")


def _first_program(segment: str) -> "tuple[str, list]":
    """The program a command segment runs, and its tokens.

    Leading ``NAME=value`` assignments are skipped (they are the thing being redacted),
    as are ``sudo``, ``nohup``, ``env``, ``xargs`` and ``timeout`` — the last with its
    duration argument. The program is taken off its path (``/usr/bin/mysql`` is
    ``mysql``). Never raises.
    """
    tokens = segment.split()
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if _ENV_ASSIGN_TOKEN_RE.match(token):
            i += 1
            continue
        name = token.lower()
        if name == "timeout":
            i += 2
            continue
        if name in _WRAPPER_COMMANDS:
            i += 1
            continue
        return os.path.basename(token).lower(), tokens
    return "", tokens


def _looks_like_a_password(value: str) -> bool:
    """Whether a `-p` value is a password rather than a database name or a port.

    A password carries a letter and is longer than a name (`mysql -p db` keeps its
    database, `mysql -psecretpass1234` loses its password). A quoted word is one
    value whatever is inside the quotes: `-p'my secret'` is judged on `my secret`.

    HARDEN-19 C: a quote need not be closed — `-p'my secret` at the end of a line is the
    whole password, and the letters of the opening quote are not letters of a value, so
    an unterminated word is judged on its length and letters like any bare one.
    """
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
        return (len(value) >= 1 and any(ch.isalpha() for ch in value)) or len(value) >= 4
    return len(value) >= 4 and any(ch.isalpha() for ch in value)


def _looks_like_a_database_name(value: str) -> bool:
    """Whether a value after a spaced `-p` is a database name, not a password.

    See `_DATABASE_NAME_RE`: `mydb` and `my_database` are databases and `secretpass1234`
    is a password (HARDEN-15 C).
    """
    return bool(_DATABASE_NAME_RE.fullmatch(value))


def _password_flag_repl(match: "re.Match", program: str) -> str:
    """The replacement for one `-p` hit: the password, or the flag as it stood.

    For the MySQL family a *spaced* `-p` is the prompt flag, so its next word is the
    database and is left alone — unless it is not a name, in which case it is a password
    after all (`mysql -p secretpass1234 db`) (HARDEN-15 C). The attached form is a
    password for every command here.
    """
    value = match.group(3)
    if not _looks_like_a_password(value):
        return match.group(0)
    if bool(match.group(2)) and program in _MYSQL_FAMILY_COMMANDS and value[:1] not in "'\"" \
            and _looks_like_a_database_name(value):
        return match.group(0)
    return f"{match.group(1)}{match.group(2)}[REDACTED]"


def _redact_aws_configure_set(segment: str) -> str:
    """Redact the value `aws configure set` is told to write, where the name says it is a
    credential. A name that does not (`set default region us-east-1`) keeps both its
    words (HARDEN-15 C).
    """
    return _AWS_CONFIGURE_SET_RE.sub(
        lambda m: m.group(0) if not _SECRET_NAME_RE.search(m.group(2))
        else f"{m.group(1)} {m.group(2)} [REDACTED]", segment)


def _redact_redis_cli_passwords(segment: str) -> str:
    """Redact redis-cli's `-a <password>`; see `_REDIS_CLI_PASSWORD_RE`."""
    return _REDIS_CLI_PASSWORD_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]"
        if _looks_like_a_password(m.group(3)) else m.group(0), segment)


def _redact_password_flags(command: str) -> str:
    """Redact the password a command takes in a flag only that program reads as one.

    Done segment by segment, because `-p`, `-a` and `aws configure set` each mean
    something else in almost every other tool (`ls -p`, `grep -a`, `pytest -p`,
    `docker run -p`): the program of the segment decides what its own flags hold
    (HARDEN-15 C).
    """
    out = []
    pos = 0
    for match in _COMMAND_SPLIT_RE.finditer(command):
        out.append(_redact_password_flags_in_segment(command[pos:match.start()]))
        out.append(match.group(0))
        pos = match.end()
    out.append(_redact_password_flags_in_segment(command[pos:]))
    return "".join(out)


def _redact_password_flags_in_segment(segment: str) -> str:
    program, tokens = _first_program(segment)
    out = segment
    if program == "aws" and "configure" in tokens and "set" in tokens:
        out = _redact_aws_configure_set(out)
    if program == "redis-cli":
        out = _redact_redis_cli_passwords(out)
    is_docker_login = program == "docker" and any(t.lower() == "login" for t in tokens)
    if not (program in _PASSWORD_OPT_COMMANDS or is_docker_login):
        return out
    return _PASSWORD_OPT_RE.sub(lambda m: _password_flag_repl(m, program), out)


def _redact_command(command: str) -> str:
    """Redact likely inline secrets from a shell command before it is
    logged or attached to an ExecutionResult.

    BUGFIX: the raw command string used to be stored un-redacted on every
    ExecutionResult (all three outcomes below) and logged verbatim on
    timeout/OSError. Any secret the caller typed inline on the command line
    (e.g. ``pytest --api-key=sk-...`` or ``-H "Authorization: Bearer
    sk-..."``) then persisted in agent trace JSONL files (via
    ExecutionResult.to_dict()), progress logs (via .summary()), and plain
    log lines — all of which tend to be archived or shared by an operator
    debugging a run. Only the option/header's value is replaced; the
    option name and the rest of the command are left intact.

    HARDEN-12 D: four more shapes the same command line carries, each of which
    is redacted with the name or the rest of the command intact — ``NAME=value``
    at the start of a command where NAME names a credential (the usual way a key
    is handed to a test command), a credential-named header (``x-api-key:``), the
    password of ``user:pass@`` in a URL, and the argument of ``-u user:pass`` and
    ``-p value`` / ``-pvalue`` for the commands that take a password there. A
    command without a secret is returned byte for byte.

    HARDEN-15 C: the same flags, three corrections — ``redis-cli -a`` and the value
    ``aws configure set`` writes under a credential-named key are redacted, a `-p`
    followed by a space for the MySQL family is the database and stays (the attached
    form is still a password), and ``--pass`` and the password of an empty-user URL
    (``redis://:pw@host``) are redacted without mangling the URL.

    HARDEN-19 B and C: the name rule is the mask's ``_name_is_a_credential``, so
    ``PGPASSWORD=…``, ``NGROK_AUTHTOKEN=…``, ``GITHUBTOKEN=…`` and ``DBPASSWORD=…`` are
    read by their words as well — ``MAX_TOKENS=100``, ``TOKENIZER=bert`` and
    ``KEYBOARD=us`` still are not — and a name that is a delimited path and sits
    mid-command is looked at too, npm's ``//registry.npmjs.org/:_authToken=…`` among them.
    And every flag value takes the shared ``_SECRET_VALUE_RE``, so a quoted password with
    a space is one value, quotes and all: ``mysql -p'my secret'``,
    ``redis-cli -a "my secret"``, ``--password='my secret'`` and
    ``-u 'admin:my secret'`` are redacted whole, and an unterminated quote runs to the
    end of the line rather than leaving half a password behind.
    """
    try:
        redacted = _SECRET_AUTH_SCHEME_OPT_RE.sub(
            lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}[REDACTED]{m.group(3)}", command)
        redacted = _SECRET_OPT_RE.sub(
            lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]"
            if m.group(3) and "[REDACTED]" not in m.group(3) else m.group(0), redacted)
        redacted = _SECRET_LONG_SPACE_RE.sub(
            lambda m: f"{m.group(1)}{m.group(3)}[REDACTED]"
            if m.group(4) and "[REDACTED]" not in m.group(4)
            and _option_names_a_credential(m.group(2)) else m.group(0), redacted)
        redacted = _SECRET_AUTH_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", redacted)
        redacted = _SECRET_HEADER_RE.sub(
            lambda m: m.group(0) if _name_is_not_a_credential(m.group(1))
            else f"{m.group(1)}{m.group(2)}{m.group(3)}[REDACTED]", redacted)
        redacted = _SECRET_ENV_ASSIGN_RE.sub(
            lambda m: m.group(0) if _name_is_not_a_credential(m.group(4))
            else f"{m.group(1)}{m.group(2)}{m.group(3)}{m.group(4)}={m.group(5)}[REDACTED]",
            redacted)
        redacted = _SECRET_PATH_ASSIGN_RE.sub(
            lambda m: m.group(0) if _name_is_not_a_credential(m.group(1))
            else f"{m.group(1)}={m.group(2)}[REDACTED]", redacted)
        redacted = _NPM_CONFIG_SET_RE.sub(
            lambda m: m.group(0) if _name_is_not_a_credential(m.group(2))
            else f"{m.group(1)}{m.group(2)}{m.group(3)}[REDACTED]", redacted)
        redacted = _SECRET_URL_USERINFO_RE.sub(
            lambda m: f"{m.group(1)}[REDACTED]{m.group(3)}", redacted)
        redacted = _SECRET_USER_QUOTED_RE.sub(
            lambda m: m.group(0) if m.group(3).isdigit() and m.group(4).isdigit()
            else f"{m.group(1)}{m.group(3)}:[REDACTED]{m.group(5) or ''}", redacted)
        redacted = _SECRET_USER_OPT_RE.sub(
            lambda m: m.group(0) if m.group(2).isdigit() and m.group(3).isdigit()   # `-u 1000:1000` is uid:gid
            else f"{m.group(1)}{m.group(2)}:[REDACTED]", redacted)
        redacted = _redact_password_flags(redacted)
        return redacted
    except Exception:  # pragma: no cover — never let redaction crash the executor
        return command


# Matches a Python traceback, from its first line through the final exception line.
_TRACEBACK_START = re.compile(r"^Traceback \(most recent call last\):", re.MULTILINE)


def _extract_traceback(stderr: str) -> str:
    """Return the *last* Python traceback block from *stderr*, or ``""``.

    Extracts from "Traceback (most recent call last):" to the end of the
    exception text.  When multiple tracebacks appear (e.g. chained exceptions)
    the last one is returned because it is most likely the root cause visible
    to the user.

    The result is capped at ``_MAX_TRACEBACK_CHARS`` to keep context compact.
    """
    if not stderr:
        return ""

    matches = list(_TRACEBACK_START.finditer(stderr))
    if not matches:
        return ""

    last_match = matches[-1]
    snippet = stderr[last_match.start():]
    return _truncate(snippet.rstrip(), _MAX_TRACEBACK_CHARS)


# Convenience factory used by AutoController (AUTO-C3)

def make_executor(
    base_dir:       str | Path,
    workspace_root: Optional[str | Path] = None,
    timeout_sec:    float = 120,
    python_bin:     Optional[str] = None,
    max_retained_workspaces: int = 5,
    pytest_serial:  bool = True,
    pytest_remote:  bool = False,
    pytest_remote_host: str = "",
    pytest_remote_tmp: str = "/tmp",
    pytest_remote_max_load_per_cpu: float = 0.75,
    pytest_remote_python: str = "python3",
    pytest_remote_activate: str = "",
    pytest_remote_hosts: tuple = (),
    pytest_remote_least_loaded: bool = False,
) -> Executor:
    """Create and return an :class:`Executor` with the given configuration.

    Parameters
    ----------
    base_dir:
        Repo root.
    workspace_root:
        Defaults to ``<base_dir>/.agent/workspace``.
    timeout_sec:
        From ``RunLimits.exec_timeout_sec`` (``agents.ini [auto] exec_timeout_sec``).
    python_bin:
        Python interpreter binary path.  Defaults to ``sys.executable``.
    max_retained_workspaces:
        From ``agents.ini [auto] workspace_retain_count`` (default 5).
        Bounds how many per-task workspace mirrors (each a full repo copy,
        see AUTO-FIX-1) are kept on disk at once. ``0`` disables pruning.
    pytest_serial:
        From ``agents.ini [executor] pytest_serial`` (default ``True``).
        RUN-3: append ``-n 0`` to a workspace pytest run whose project config
        asks for an xdist pool, so one file runs in one process.
    pytest_remote:
        326: run pytest acceptance commands on a remote SSH host instead of
        locally (``agents.ini [executor] pytest_remote``, default ``False``).
    pytest_remote_host:
        SSH destination accepted by the local ``ssh`` client.
    pytest_remote_tmp:
        Remote staging root (default ``/tmp``).
    pytest_remote_max_load_per_cpu:
        Overload threshold: load average / logical CPU count (default ``0.75``).
    pytest_remote_python:
        Interpreter used for pytest on the remote host (default ``python3``).
    pytest_remote_activate:
        Optional remote shell command (e.g. ``source …/bin/activate``) run
        before pytest.
    pytest_remote_hosts:
        327: the ordered remote host pool (a sequence of
        :class:`RemotePytestHost`). When non-empty it wins over the scalar
        single-host settings; empty keeps the legacy one-host behaviour.
    pytest_remote_least_loaded:
        Preflight the complete pool and try eligible hosts in ascending
        load-per-CPU order. Enabled for cross-judge cells; off by default.
    """
    return Executor(
        base_dir       = base_dir,
        workspace_root = workspace_root,
        timeout_sec    = timeout_sec,
        python_bin     = python_bin,
        max_retained_workspaces = max_retained_workspaces,
        pytest_serial  = pytest_serial,
        pytest_remote  = pytest_remote,
        pytest_remote_host = pytest_remote_host,
        pytest_remote_tmp = pytest_remote_tmp,
        pytest_remote_max_load_per_cpu = pytest_remote_max_load_per_cpu,
        pytest_remote_python = pytest_remote_python,
        pytest_remote_activate = pytest_remote_activate,
        pytest_remote_hosts = pytest_remote_hosts,
        pytest_remote_least_loaded = pytest_remote_least_loaded,
    )
