"""tests/test_326_remote_pytest.py — 326: run acceptance pytest on a remote SSH host.

The executor gains an opt-in remote pytest mode.  When ``[executor]
pytest_remote`` is enabled, a pytest acceptance command is dispatched to a
configured SSH host: a load preflight decides remote vs local, the prepared
workspace is archived/transferred/extracted into a unique per-invocation remote
directory, pytest runs there with the selected remote interpreter, and any
infrastructure failure falls back to the same pytest command in the already
prepared local workspace.  Local mode remains the default; non-pytest checks
and ``run_raw()`` always run locally.

These tests are offline: the SSH/scp/tar transport is stubbed at the executor's
own seams (``_remote_preflight`` / ``_remote_stage`` / ``_remote_run_process``
/ ``_remote_cleanup``), so no host or credential is needed.
"""

from __future__ import annotations

import configparser
import io
import json
import sys
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.auto.executor import (
    ExecutionResult, Executor, _REMOTE_RC_MARKER, _RemoteInfraError, make_executor,
)
from tools.auto.inner_loop import make_inner_loop


# ── helpers ───────────────────────────────────────────────────────────────────

def _repo(tmp_path: Path) -> Path:
    """A small repo whose pytest.ini asks for an xdist pool (so the serial flag applies)."""
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -n auto -q\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (tmp_path / "tests" / "test_fail.py").write_text("def test_fail():\n    assert False\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("VALUE = 'ok'\n", encoding="utf-8")
    return tmp_path


def _task_ok() -> dict:
    return {
        "id": "T1",
        "acceptance_check": "python -m pytest tests/test_ok.py -q",
        "target_files": ["tests/test_ok.py"],
    }


def _task_fail() -> dict:
    return {
        "id": "T1",
        "acceptance_check": "python -m pytest tests/test_fail.py -q",
        "target_files": ["tests/test_fail.py"],
    }


def _remote_exit(rc: int, out: str = "", err: str = "") -> ExecutionResult:
    """A canned local SSH-side result carrying a completed remote pytest exit code."""
    return ExecutionResult(
        exit_code=0,
        stdout=f"{out}{_REMOTE_RC_MARKER}={rc}\n",
        stderr=err,
        command="ssh -T hp …",
        task_id="T1",
    )


@pytest.fixture(autouse=True)
def _stub_artifact_sync_for_offline_tests(monkeypatch, request):
    """Keep normal offline cases from contacting SSH during post-test sync."""
    if request.node.name == "test_remote_worktree_diff_returns_nested_reports_and_deletions":
        return
    monkeypatch.setattr(Executor, "_remote_copy_back_outputs",
                        lambda self, remote_dir, workspace, task_id: ([], [], ""))


@dataclass
class _CoderResult:
    succeeded: bool = True
    files_written: list = field(default_factory=list)
    files_skipped: list = field(default_factory=list)
    error: str = ""
    raw_response: str = ""


class _RecordingCoder:
    def generate(self, task, base_dir, prior_feedback=None, **kwargs):
        return _CoderResult()


class _ApprovingValidator:
    def approve(self, task, exec_result, coder_result, *, base_dir=None):
        return True, ""


# ── 1. local mode is the default and never invokes SSH ────────────────────────

def test_local_mode_is_default_and_does_not_invoke_ssh(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path))
    assert ex._pytest_remote is False
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: pytest.fail("SSH invoked in local mode"))
    r = ex.run(_task_ok())
    assert r.passed, r.stderr
    assert "remote pytest" not in (r.stdout + r.stderr)


# ── 2. load preflight before packaging; overloaded → local, no archive ───────

def test_overloaded_host_runs_locally_with_diagnostic_and_no_staging(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp",
                       pytest_remote_max_load_per_cpu=0.75)
    # load 8 / 8 CPUs = 1.0 > 0.75 → overloaded
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (8.0, 8))
    staged = []
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: staged.append(a))
    r = ex.run(_task_ok())
    assert staged == []                       # no archive/copy
    assert r.passed, r.stderr                 # local pytest ran and passed
    combined = r.stdout + r.stderr
    assert "remote host overloaded" in combined
    assert "pytest retried locally" in combined


def test_host_at_the_limit_proceeds_remotely(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp",
                       pytest_remote_max_load_per_cpu=0.75)
    # load 6 / 8 = 0.75 is NOT greater than 0.75 → proceed remotely (per ticket example)
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (6.0, 8))
    staged = []
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: staged.append(a))
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: _remote_exit(0, out="collected 1 item\n"))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)
    r = ex.run(_task_ok())
    assert len(staged) == 1
    assert r.passed and r.exit_code == 0


def test_host_below_threshold_proceeds_remotely(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (2.0, 8))   # 0.25
    staged, cleaned = [], []
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: staged.append(a))
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: _remote_exit(0, out="collected 1 item\n"))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: cleaned.append(a))
    r = ex.run(_task_ok())
    assert len(staged) == 1
    assert len(cleaned) == 1
    assert r.passed and r.exit_code == 0
    assert "collected 1 item" in r.stdout
    assert _REMOTE_RC_MARKER not in r.stdout   # sentinel stripped from reported output


# ── 3. preflight failure / unusable load data → local fallback ────────────────

def test_preflight_failure_falls_back_locally(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: None)     # ssh unavailable / malformed
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: pytest.fail("no staging on preflight failure"))
    r = ex.run(_task_ok())
    assert r.passed, r.stderr
    combined = r.stdout + r.stderr
    assert "SSH preflight failed" in combined
    assert "pytest retried locally" in combined


def test_preflight_unusable_load_data_falls_back_locally(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    # a remote that returns 0 logical CPUs is unusable
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 0))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: pytest.fail("no staging"))
    r = ex.run(_task_ok())
    assert r.passed
    assert "SSH preflight" in (r.stdout + r.stderr)
    assert "pytest retried locally" in (r.stdout + r.stderr)


# ── 4. no-op checks, non-pytest checks and run_raw stay local ─────────────────

def test_noop_checks_take_early_returns(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: pytest.fail("no preflight for no-op"))
    r = ex.run({"id": "T1", "acceptance_check": "true", "target_files": []})
    assert r.passed and r.exit_code == 0
    r = ex.run({"id": "T1", "acceptance_check": "false", "target_files": []})
    assert not r.passed and r.exit_code == 1


def test_non_pytest_check_stays_local(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / "script.py").write_text("print('ok')\n", encoding="utf-8")
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: pytest.fail("no preflight for non-pytest"))
    r = ex.run({"id": "T1", "acceptance_check": "python script.py", "target_files": ["script.py"]})
    assert r.passed, r.stderr


def test_run_raw_stays_local(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: pytest.fail("no preflight for run_raw"))
    r = ex.run_raw(f"{sys.executable} -c \"print('raw')\"")
    assert r.passed, r.stderr
    assert r.task_id == ""


# ── 5. interpreter rewriting (bare pytest, python -m, compound/piped) ────────

def _rewrite_executor(tmp_path):
    return make_executor(_repo(tmp_path), pytest_remote=True,
                         pytest_remote_host="ssh@hp", pytest_remote_python="/p/venv/bin/python")


@pytest.mark.parametrize("command", [
    "pytest tests -q",
    "python -m pytest tests/test_ok.py -q",
    "/usr/bin/python3 -m pytest tests -k foo",
    "python3.11 -m pytest tests -k 'foo and bar'",
    "python -X dev -m pytest tests",
    "FOO=1 pytest -q",
    "timeout 600 pytest tests",
    "uv run pytest -q",
    "pytest a | tail -5; echo done",
    "cd sub && pytest tests",
    "python -m pytest -q 2>&1 | tee run.log",
    "pytest 'a|b' | cat",
])
def test_interpreter_rewriting_covers_pytest_forms(tmp_path, command):
    ex = _rewrite_executor(tmp_path)
    out = ex._rewrite_remote_python(command)
    assert "/p/venv/bin/python" in out
    assert "-m pytest" in out
    # the local python_bin must never leak to the remote host
    assert ex._python_bin not in out


@pytest.mark.parametrize("command", [
    "python script.py",
    "grep pytest log.txt",
    "echo pytest",
    "",
])
def test_interpreter_rewriting_leaves_non_pytest_alone(tmp_path, command):
    ex = _rewrite_executor(tmp_path)
    assert ex._rewrite_remote_python(command) == command


# ── 6. remote command construction: PYTHONPATH, interpreter, activation ──────

def test_remote_command_uses_remote_workspace_first_pythonpath(tmp_path):
    repo = _repo(tmp_path)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp",
                       pytest_remote_python="/p/venv/bin/python")
    argv, shell = ex._remote_pytest_command("/tmp/run_abc", "python -m pytest tests/test_ok.py -q")
    assert "PYTHONPATH=/tmp/run_abc" in argv[3]
    assert "/p/venv/bin/python" in argv[3]
    assert "-m pytest" in argv[3]
    assert "tests/test_ok.py" in argv[3]
    assert ".jan_remote_pytest_baseline.json" in argv[3]
    # no local source/workspace path leaks into the remote import path
    assert str(repo.resolve()) not in argv[3]


def test_remote_command_replaces_local_dwg2look_python_with_remote_ini_python(tmp_path):
    repo = _repo(tmp_path)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="hp8.local",
                       pytest_remote_python="/remote/venv/bin/python")
    _argv, shell = ex._remote_pytest_command(
        "/tmp/run_abc",
        "DWG2LOOK_PYTHON=/local/venv/bin/python python3 -m pytest tests -q")
    assert "DWG2LOOK_PYTHON=/remote/venv/bin/python" in shell
    assert "/local/venv/bin/python" not in shell
    assert "/remote/venv/bin/python -m pytest" in shell


def test_remote_worktree_diff_returns_nested_reports_and_deletions(tmp_path, monkeypatch):
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    repo = _repo(repo_dir)
    workspace = tmp_path / "agent-worktree"
    workspace.mkdir()
    archive_bytes = io.BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w:gz") as archive:
        outputs = {
            "tmp/report/file.txt": b"pytest report\n",
            "reports/file2.txt": b"other generated report\n",
        }
        for name, data in outputs.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        manifest = json.dumps({
            "changed": sorted(outputs),
            "deleted": ["old-result.txt"],
        }).encode("utf-8")
        info = tarfile.TarInfo(".jan_remote_pytest_result.json")
        info.size = len(manifest)
        archive.addfile(info, io.BytesIO(manifest))
    payload = archive_bytes.getvalue()

    def fake_run(argv, *, stdout, **kwargs):
        stdout.write(payload)
        return type("Proc", (), {"returncode": 0, "stderr": b""})()

    import tools.auto.executor as executor_module
    monkeypatch.setattr(executor_module.subprocess, "run", fake_run)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="hp8.local")
    (workspace / "old-result.txt").write_text("stale\n", encoding="utf-8")
    copied, deleted, error = ex._remote_copy_back_outputs("/tmp/run_abc", workspace, "T1")
    assert copied == ["reports/file2.txt", "tmp/report/file.txt"]
    assert deleted == ["old-result.txt"]
    assert error == ""
    for name, data in outputs.items():
        assert (workspace / name).read_bytes() == data
    assert not (workspace / "old-result.txt").exists()


def test_remote_test_artifacts_return_before_cleanup_without_shell_redirect(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="hp8.local")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: _remote_exit(0, out=""))
    events = []

    def copy_back(remote_dir, workspace, task_id):
        events.append(("sync", task_id))
        (workspace / "tmp" / "report").mkdir(parents=True)
        (workspace / "tmp" / "report" / "file.txt").write_text("pytest report\n", encoding="utf-8")
        (workspace / "reports").mkdir()
        (workspace / "reports" / "file2.txt").write_text("generated by test\n", encoding="utf-8")
        return ["tmp/report/file.txt", "reports/file2.txt"], [], ""

    def cleanup(remote_dir, workspace, task_id):
        events.append(("cleanup", None))
        assert (workspace / "tmp" / "report" / "file.txt").is_file()
        assert (workspace / "reports" / "file2.txt").is_file()

    monkeypatch.setattr(ex, "_remote_copy_back_outputs", copy_back)
    monkeypatch.setattr(ex, "_remote_cleanup", cleanup)
    task = {"id": "T1", "acceptance_check":
            "python -m pytest tests/test_ok.py -q",
            "target_files": ["tests/test_ok.py"]}
    result = ex.run(task)
    assert result.passed
    assert events == [("sync", "T1"), ("cleanup", None)]
    assert "tmp/report/file.txt" in result.stdout


def test_remote_head_tail_pipeline_keeps_output_lines_like_local_shell(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="hp8.local")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: _remote_exit(0, out="first test line\nlast test line\n"))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)
    task = {"id": "T1", "acceptance_check":
            "python -m pytest tests/test_ok.py -q | head -n 1; "
            "python -m pytest tests/test_ok.py -q | tail -n 1",
            "target_files": ["tests/test_ok.py"]}
    result = ex.run(task)
    assert result.stdout == "first test line\nlast test line"


def test_remote_command_recognizes_quoted_dwg2look_python_variable(tmp_path):
    repo = _repo(tmp_path)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="hp8.local",
                       pytest_remote_python="/remote/venv/bin/python")
    _argv, shell = ex._remote_pytest_command(
        "/tmp/run_abc",
        'export DWG2LOOK_PYTHON=/local/venv/bin/python; '
        '"$DWG2LOOK_PYTHON" -m pytest tests -q')
    assert "/remote/venv/bin/python -m pytest" in shell
    assert "/local/venv/bin/python" not in shell


def test_remote_preserves_serial_flag_and_args(tmp_path):
    repo = _repo(tmp_path)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp",
                       pytest_remote_python="/p/venv/bin/python")
    ws = ex._prepare_workspace("T1", ["tests/test_ok.py"])
    command = ex._serialise_pytest(ex._resolve_command("python -m pytest tests/test_ok.py -q",
                                                       ["tests/test_ok.py"], ws))
    assert command.endswith("-n 0")
    _argv, shell = ex._remote_pytest_command("/tmp/run_abc", command)
    assert "-n 0" in shell
    assert "tests/test_ok.py" in shell


def test_remote_activation_command_is_used_when_configured(tmp_path):
    repo = _repo(tmp_path)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp",
                       pytest_remote_python="/p/venv/bin/python",
                       pytest_remote_activate="source /p/venv/bin/activate")
    _argv, shell = ex._remote_pytest_command("/tmp/r", "pytest tests")
    assert "source /p/venv/bin/activate" in shell
    assert "/p/venv/bin/python" in shell

    ex2 = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp",
                        pytest_remote_python="/p/venv/bin/python")
    _argv2, shell2 = ex2._remote_pytest_command("/tmp/r", "pytest tests")
    assert "activate" not in shell2
    assert "/p/venv/bin/python" in shell2


# ── 7. outcome interpretation ─────────────────────────────────────────────────

def test_remote_exit_zero_passes(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: _remote_exit(0, out="1 passed\n"))
    cleaned = []
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: cleaned.append(a))
    r = ex.run(_task_ok())
    assert r.passed and r.exit_code == 0
    assert "1 passed" in r.stdout
    assert len(cleaned) == 1


def test_remote_nonzero_pytest_exit_is_a_failure_without_local_retry(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: _remote_exit(3, err="no tests collected\n"))
    cleaned = []
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: cleaned.append(a))
    r = ex.run(_task_ok())
    assert r.exit_code == 3 and not r.passed
    assert "no tests collected" in r.stderr
    assert "retried locally" not in (r.stdout + r.stderr)   # no local retry on a real pytest result
    assert len(cleaned) == 1


# ── 8. infrastructure failure → local fallback with both diagnostics ─────────

def test_remote_transport_failure_triggers_local_fallback(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(
        ex, "_remote_run_process",
        lambda *a, **k: ExecutionResult(exit_code=255, task_id="T1",
                                        stdout="ssh: connect to host hp port 22: Connection refused\n"),
    )
    cleaned = []
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: cleaned.append(a))
    r = ex.run(_task_ok())
    assert r.passed, r.stderr                       # local pytest passed
    combined = r.stdout + r.stderr
    assert "Connection refused" in combined          # remote diagnostic retained
    assert "retried locally" in combined
    assert len(cleaned) == 1


def test_remote_staging_failure_falls_back_locally(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))

    def _stage(*a, **k):
        raise _RemoteInfraError("scp: no such file or directory")
    monkeypatch.setattr(ex, "_remote_stage", _stage)
    cleaned = []
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: cleaned.append(a))
    r = ex.run(_task_ok())
    assert r.passed, r.stderr
    combined = r.stdout + r.stderr
    assert "scp: no such file" in combined
    assert "retried locally" in combined
    assert len(cleaned) == 1


def test_local_fallback_failure_contains_both_diagnostics(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(
        ex, "_remote_run_process",
        lambda *a, **k: ExecutionResult(exit_code=255, task_id="T1",
                                        stdout="ssh: Connection refused\n"),
    )
    r = ex.run(_task_fail())                       # local pytest also fails
    assert not r.passed
    combined = r.stdout + r.stderr
    assert "Connection refused" in combined         # remote diagnostic
    assert "retried locally" in combined
    assert "failed" in combined                     # local failure output
    assert "assert False" in combined or "1 failed" in combined


# ── 9. timeout and interruption ───────────────────────────────────────────────

def test_remote_timeout_falls_back_and_cleans_up(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp", timeout_sec=5)
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: ExecutionResult(exit_code=-1, timed_out=True, task_id="T1"))
    cleaned = []
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: cleaned.append(a))
    r = ex.run(_task_ok())
    assert r.passed, r.stderr                       # local fallback after the remote timeout
    assert "timed out" in (r.stdout + r.stderr)
    assert len(cleaned) == 1


def test_user_interruption_propagates_without_fallback(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)

    def _run(*a, **k):
        raise KeyboardInterrupt()
    monkeypatch.setattr(ex, "_remote_run_process", _run)
    cleaned = []
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: cleaned.append(a))
    with pytest.raises(KeyboardInterrupt):
        ex.run(_task_ok())
    assert len(cleaned) == 1


# ── 10. unique remote dirs and independent cleanup ────────────────────────────

def test_concurrent_runs_get_distinct_remote_dirs(tmp_path):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp",
                       pytest_remote_tmp="/tmp")
    d1 = ex._remote_unique_dir("T1")
    d2 = ex._remote_unique_dir("T1")
    assert d1 != d2
    assert d1.startswith("/tmp/") and d2.startswith("/tmp/")


def test_cleanup_only_removes_its_own_dir(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    cmds = []
    monkeypatch.setattr(ex, "_execute",
                        lambda cmd, **kw: cmds.append(cmd) or ExecutionResult(exit_code=0))
    ex._remote_cleanup("/tmp/run_a", tmp_path, "T1")
    assert any("rm -rf /tmp/run_a" in c for c in cmds)
    assert all("run_b" not in c for c in cmds)


# ── 11. remote run reuses the executor's bounded capture machinery ────────────

def test_remote_run_process_uses_execute_bounded_capture(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    seen = {}
    monkeypatch.setattr(ex, "_execute",
                        lambda cmd, **kw: seen.update(kw) or _remote_exit(0))
    ex._remote_run_process(["ssh", "-T", "hp", "cmd"], "ssh -T hp cmd",
                           cwd=tmp_path, task_id="T1", timeout=7)
    assert seen.get("_shell") is False              # not a shell string — bounded capture still applies
    assert seen.get("_argv") == ["ssh", "-T", "hp", "cmd"]
    assert seen.get("_timeout") == 7


def test_remote_preflight_parses_load_and_nproc(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp")
    # the preflight command is `cut -d' ' -f1 /proc/loadavg; nproc` → one field, one count
    monkeypatch.setattr(ex, "_execute",
                        lambda cmd, **kw: ExecutionResult(exit_code=0, stdout="0.50\n8\n"))
    assert ex._remote_preflight(tmp_path, "T1", 5) == (0.50, 8)


def test_remote_preflight_checks_configured_python_before_accepting_host(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="hp8.local",
                       pytest_remote_python="/remote/venv/bin/python")
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        if len(commands) == 1:
            return ExecutionResult(exit_code=1, stderr="test: not found")
        return ExecutionResult(exit_code=0, stdout="0.50\n8\n")

    monkeypatch.setattr(ex, "_execute", execute)
    assert ex._remote_preflight(tmp_path, "T1", 5) is None
    assert "test -x /remote/venv/bin/python" in commands[0]
    assert ex._remote_preflight(tmp_path, "T1", 5) == (0.50, 8)


def test_remote_preflight_resolves_a_bare_configured_python(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="hp8.local",
                       pytest_remote_python="python3")
    commands = []
    monkeypatch.setattr(ex, "_execute", lambda command, **kwargs:
                        commands.append(command) or ExecutionResult(exit_code=0,
                                                                     stdout="0.50\n8\n"))
    assert ex._remote_preflight(tmp_path, "T1", 5) == (0.50, 8)
    assert "command -v python3" in commands[0]


def test_remote_preflight_nonzero_or_garbage_returns_none(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_execute",
                        lambda cmd, **kw: ExecutionResult(exit_code=255, stdout=""))
    assert ex._remote_preflight(tmp_path, "T1", 5) is None
    monkeypatch.setattr(ex, "_execute",
                        lambda cmd, **kw: ExecutionResult(exit_code=0, stdout="not-a-load\nx\n"))
    assert ex._remote_preflight(tmp_path, "T1", 5) is None


def test_remote_stage_with_disabled_timeout_does_not_crash(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("x", encoding="utf-8")
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp")
    cmds = []
    monkeypatch.setattr(ex, "_execute",
                        lambda cmd, **kw: cmds.append(cmd) or ExecutionResult(exit_code=0))
    # timeout=None (a disabled executor timeout) must not crash the staging path
    ex._remote_stage(ws, "/tmp/run_abc", "T1", None)
    assert any("tar xzf" in c for c in cmds)


# ── 12. local workspace retention unchanged ───────────────────────────────────

def test_remote_run_keeps_local_workspace_and_retention(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    ex = make_executor(repo, workspace_root=tmp_path / "ws", pytest_remote=True,
                       pytest_remote_host="ssh@hp", max_retained_workspaces=1)
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_remote_run_process", lambda *a, **k: _remote_exit(0))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)
    r = ex.run(_task_ok())
    assert r.passed
    # the local workspace is still retained (remote staging is independent of it)
    assert (tmp_path / "ws" / "T1").exists()
    # remote cleanup never touches the local workspace
    assert not any(p.name.startswith("remote") for p in (tmp_path / "ws").iterdir())


# ── 13. config wiring and fail-open ───────────────────────────────────────────

def test_config_reaches_the_task_loop_executor(tmp_path):
    cfg = configparser.ConfigParser()
    cfg.read_string(
        "[executor]\n"
        "pytest_remote = true\n"
        "pytest_remote_host = ssh@hp\n"
        "pytest_remote_python = /p/venv/bin/python\n"
        "pytest_remote_activate = source /p/venv/bin/activate\n"
    )
    loop = make_inner_loop(cfg, tmp_path, coder=_RecordingCoder(), validator=_ApprovingValidator())
    assert loop.executor._pytest_remote is True
    assert loop.executor._pytest_remote_host == "ssh@hp"
    assert loop.executor._pytest_remote_python == "/p/venv/bin/python"
    assert loop.executor._pytest_remote_activate == "source /p/venv/bin/activate"


def test_controller_passes_remote_settings_to_regression_executor():
    src = (PROJECT_ROOT / "tools" / "auto" / "controller.py").read_text(encoding="utf-8")
    g5 = src[src.index("# AUTO-G5: executor + bug_fix_loop"):]
    call = g5[:g5.index("bug_fix_loop = ")]
    assert 'safe_getboolean(cfg, "executor", "pytest_remote", fallback=False)' in call
    assert 'cfg.get("executor", "pytest_remote_host", fallback="")' in call
    assert 'cfg.get("executor", "pytest_remote_tmp", fallback="/tmp")' in call
    assert 'cfg.get("executor", "pytest_remote_python", fallback="python3")' in call
    assert 'cfg.get("executor", "pytest_remote_activate", fallback="")' in call


def test_malformed_load_cap_falls_back_to_default(tmp_path):
    ex = make_executor(tmp_path, pytest_remote_max_load_per_cpu="abc")
    assert ex._pytest_remote_max_load_per_cpu == 0.75


def test_remote_settings_default_to_disabled(tmp_path):
    ex = make_executor(tmp_path)
    assert ex._pytest_remote is False
    assert ex._pytest_remote_host == ""
    assert ex._pytest_remote_tmp == "/tmp"
    assert ex._pytest_remote_max_load_per_cpu == 0.75
    assert ex._pytest_remote_python == "python3"
    assert ex._pytest_remote_activate == ""
