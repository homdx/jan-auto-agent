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
from tests._contest_subprocess_env import clean_external_pytest_env

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.auto.executor import (
    ExecutionResult, Executor, RemotePytestHost, _REMOTE_RC_MARKER, _RemoteInfraError,
    make_executor,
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
    if request.node.name in {
        "test_remote_worktree_diff_returns_nested_reports_and_deletions",
        "test_remote_copyback_reaps_ssh_on_timeout_or_interrupt[False]",
        "test_remote_copyback_reaps_ssh_on_timeout_or_interrupt[True]",
    }:
        return
    monkeypatch.setattr(Executor, "_remote_copy_back_outputs",
                        lambda self, remote_dir, workspace, task_id, timeout=None: ([], [], ""))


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


@pytest.mark.parametrize("remote", [False, True])
def test_local_or_remote_fallback_keeps_piped_pytest_failure(tmp_path, monkeypatch, remote):
    repo = _repo(tmp_path)
    ex = make_executor(repo, pytest_remote=remote, pytest_remote_host="ssh@hp")
    command = (f"{sys.executable} -m pytest tests/test_fail.py -q -o addopts=\"\" "
               "2>&1 | tail -5")
    if remote:
        # A failed preflight selects local fallback without staging or SSH tests.
        monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: None)
        monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: pytest.fail("must not stage"))

    result = ex.run_pytest_in_directory(command, cwd=repo)

    assert result.exit_code == 1, result.stdout
    assert "1 failed" in result.stdout
    if remote:
        assert "pytest retried locally" in result.stdout + result.stderr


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


def test_host_below_threshold_proceeds_remotely_and_logs_preflight(tmp_path, monkeypatch, caplog):
    import logging

    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (2.0, 8))   # 0.25
    staged, cleaned = [], []
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: staged.append(a))
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: _remote_exit(0, out="collected 1 item\n"))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: cleaned.append(a))
    with caplog.at_level(logging.INFO, logger="tools.auto.executor"):
        r = ex.run(_task_ok())
    assert len(staged) == 1
    assert len(cleaned) == 1
    assert r.passed and r.exit_code == 0
    assert "collected 1 item" in r.stdout
    assert _REMOTE_RC_MARKER not in r.stdout   # sentinel stripped from reported output
    assert [item["phase"] for item in r._remote_preflight] == ["staging"]
    assert all(item["python_check"] == "passed" for item in r._remote_preflight)
    assert all(item["load_per_cpu"] == 0.25 for item in r._remote_preflight)
    assert "staging preflight" in caplog.text
    assert "load 2.00 / 8 CPUs = 0.25 per CPU (limit 0.75)" in caplog.text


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
    assert "/tmp/run_abc/.jan_remote_pytest_baseline.json" not in argv[3]
    # no local source/workspace path leaks into the remote import path
    assert str(repo.resolve()) not in argv[3]


def test_remote_command_embeds_the_expected_per_run_marker(tmp_path):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    marker = f"{_REMOTE_RC_MARKER}_unique_nonce"
    argv, _shell = ex._remote_pytest_command("/tmp/run_abc", "pytest tests", marker)
    assert f"echo {marker}=$__jan_remote_first_failure_rc" in argv[3]


@pytest.mark.parametrize(("test_file", "expected_rc"), [("test_ok.py", 0), ("test_fail.py", 1)])
def test_remote_pipeline_preserves_pytest_exit_code(tmp_path, test_file, expected_rc):
    import subprocess
    import tools.auto.executor as executor_module

    repo = tmp_path / "remote"
    repo.mkdir()
    repo = _repo(repo)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp",
                       pytest_remote_python=sys.executable)
    marker = f"{_REMOTE_RC_MARKER}_pipeline_failure"
    command = (f"{sys.executable} -m pytest tests/{test_file} -q -o addopts=\"\" "
               "2>&1 | tail -5")
    argv, _shell = ex._remote_pytest_command(str(repo), command, marker)

    # Execute the generated remote-shell payload locally, without SSH, to
    # verify the status the marker would carry back from this piped test.
    completed = subprocess.run(["bash", "-c", argv[3]], capture_output=True, text=True,
                               env=clean_external_pytest_env())
    baseline = Path(f"{repo}{executor_module._REMOTE_ARTIFACT_BASELINE}")
    baseline.unlink(missing_ok=True)

    result = ExecutionResult(stdout=completed.stdout, stderr=completed.stderr,
                             exit_code=completed.returncode)
    result._remote_marker = marker
    pytest_rc, valid = Executor._remote_result_from_output(result)
    assert completed.returncode == 0, completed.stderr
    assert valid
    assert pytest_rc == expected_rc, completed.stdout


def test_remote_pipeline_failure_survives_successful_cleanup_command(tmp_path):
    import shlex
    import subprocess
    import tools.auto.executor as executor_module

    repo = tmp_path / "remote-cleanup"
    repo.mkdir()
    repo = _repo(repo)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp",
                       pytest_remote_python=sys.executable)
    marker = f"{_REMOTE_RC_MARKER}_cleanup_failure"
    cleanup_marker = tmp_path / "cleanup-ran"
    command = (
        f"{sys.executable} -m pytest tests/test_fail.py -q -o addopts= "
        f"2>&1 | tail -5; touch {shlex.quote(str(cleanup_marker))}"
    )
    argv, _shell = ex._remote_pytest_command(str(repo), command, marker)

    # A cleanup command after pytest must still run, but it must not replace
    # pytest's failing status in the remote result marker.
    completed = subprocess.run(["bash", "-c", argv[3]], capture_output=True, text=True)
    baseline = Path(f"{repo}{executor_module._REMOTE_ARTIFACT_BASELINE}")
    baseline.unlink(missing_ok=True)

    result = ExecutionResult(stdout=completed.stdout, stderr=completed.stderr,
                             exit_code=completed.returncode)
    result._remote_marker = marker
    pytest_rc, valid = Executor._remote_result_from_output(result)
    assert completed.returncode == 0, completed.stderr
    assert cleanup_marker.exists()
    assert valid
    assert pytest_rc == 1, completed.stdout


def test_remote_capture_keeps_a_trailing_sentinel_after_noisy_output():
    import tempfile
    import tools.auto.executor as executor_module

    marker = f"{_REMOTE_RC_MARKER}_nonce=0"
    with tempfile.TemporaryFile() as output:
        output.write(("x" * (executor_module._MAX_OUTPUT_CHARS + 4096)
                      + "\n" + marker + "\n").encode())
        captured = executor_module._read_capped_with_tail(output)
    result = ExecutionResult(stdout=captured)
    result._remote_marker = marker.rsplit("=", 1)[0]
    assert "truncated" in captured
    assert captured.rstrip().endswith(marker)
    assert Executor._remote_result_from_output(result) == (0, True)


def test_remote_command_exports_pythonpath_for_later_compound_command(tmp_path):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp",
                       pytest_remote_python="/p/venv/bin/python")
    argv, _shell = ex._remote_pytest_command("/tmp/run_abc", "cd tests && pytest test_ok.py")
    assert "export PYTHONPATH=/tmp/run_abc;" in argv[3]
    assert "cd tests && /p/venv/bin/python -m pytest" in argv[3]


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


def test_remote_assignment_rewrite_leaves_non_pytest_command_alone(tmp_path):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="hp8.local",
                       pytest_remote_python="/remote/venv/bin/python")
    _argv, shell = ex._remote_pytest_command(
        "/tmp/run_abc",
        "DWG2LOOK_PYTHON=/helper/venv/bin/python helper_tool --check && python -m pytest")
    assert "DWG2LOOK_PYTHON=/helper/venv/bin/python helper_tool --check" in shell


def test_remote_assignment_rewrite_does_not_change_quoted_pytest_filter(tmp_path):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="hp8.local",
                       pytest_remote_python="/remote/venv/bin/python")
    command = ('python -m pytest tests -q -k '
               '"DWG2LOOK_PYTHON=/local/venv/bin/python; echo injected"')
    argv, _shell = ex._remote_pytest_command("/tmp/run_abc", command)
    assert '-k "DWG2LOOK_PYTHON=/local/venv/bin/python; echo injected"' in argv[3]


def test_export_is_not_rewritten_when_variable_only_appears_in_filter(tmp_path):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="hp8.local",
                       pytest_remote_python="/remote/venv/bin/python")
    command = ('export DWG2LOOK_PYTHON=/local/venv/bin/python; '
               'python -m pytest -k "$DWG2LOOK_PYTHON"')
    argv, _shell = ex._remote_pytest_command("/tmp/run_abc", command)
    assert "export DWG2LOOK_PYTHON=/local/venv/bin/python" in argv[3]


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
            "created_dirs": ["new-empty/nested"],
            "deleted_dirs": ["old-empty"],
        }).encode("utf-8")
        info = tarfile.TarInfo(".jan_remote_pytest_result.json")
        info.size = len(manifest)
        archive.addfile(info, io.BytesIO(manifest))
    payload = archive_bytes.getvalue()

    seen = {}
    class FakeProcess:
        returncode = 0
        def wait(self, timeout=None):
            seen["timeout"] = timeout
            return 0

    def fake_popen(argv, *, stdout, **kwargs):
        seen["popen_kwargs"] = kwargs
        stdout.write(payload)
        return FakeProcess()

    import tools.auto.executor as executor_module
    monkeypatch.setattr(executor_module.subprocess, "Popen", fake_popen)
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="hp8.local")
    (workspace / "old-result.txt").write_text("stale\n", encoding="utf-8")
    (workspace / "old-empty").mkdir()
    copied, deleted, error = ex._remote_copy_back_outputs(
        "/tmp/run_abc", workspace, "T1", timeout=7)
    assert copied == ["reports/file2.txt", "tmp/report/file.txt"]
    assert deleted == ["old-result.txt"]
    assert error == ""
    for name, data in outputs.items():
        assert (workspace / name).read_bytes() == data
    assert not (workspace / "old-result.txt").exists()
    assert (workspace / "new-empty" / "nested").is_dir()
    assert not (workspace / "old-empty").exists()
    assert seen["timeout"] == 7
    assert seen["popen_kwargs"]["start_new_session"] is True


def test_remote_artifact_scripts_track_empty_directory_changes(tmp_path):
    import subprocess
    import tools.auto.executor as executor_module

    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "old-empty").mkdir()
    baseline = tmp_path / "baseline.json"
    subprocess.run([sys.executable, "-c", executor_module._REMOTE_ARTIFACT_BASELINE_SCRIPT,
                    str(baseline)], cwd=remote, check=True)
    (remote / "old-empty").rmdir()
    (remote / "new-empty" / "nested").mkdir(parents=True)
    result = subprocess.run(
        [sys.executable, "-c", executor_module._REMOTE_ARTIFACT_SYNC_SCRIPT,
         str(baseline), executor_module._REMOTE_ARTIFACT_RESULT],
        cwd=remote, check=True, stdout=subprocess.PIPE,
    )
    with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:gz") as archive:
        manifest_member = archive.extractfile(executor_module._REMOTE_ARTIFACT_RESULT)
        manifest = json.load(manifest_member)
    assert manifest["created_dirs"] == ["new-empty", "new-empty/nested"]
    assert manifest["deleted_dirs"] == ["old-empty"]


def test_remote_test_artifacts_return_before_cleanup_without_shell_redirect(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="hp8.local")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: _remote_exit(0, out=""))
    events = []

    def copy_back(remote_dir, workspace, task_id, timeout=None):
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


def test_remote_result_uses_real_final_sentinel_and_preserves_output_collision():
    output = (f"test output\n{_REMOTE_RC_MARKER}=0\n"
              f"1 failed\n{_REMOTE_RC_MARKER}=1\n")
    result = ExecutionResult(exit_code=0, stdout=output)
    assert Executor._remote_result_from_output(result) == (1, True)
    assert Executor._strip_remote_marker(output) == (
        f"test output\n{_REMOTE_RC_MARKER}=0\n1 failed")
    stderr_collision = ExecutionResult(stdout=f"{_REMOTE_RC_MARKER}=1\n",
                                       stderr=f"{_REMOTE_RC_MARKER}=0\n")
    assert Executor._remote_result_from_output(stderr_collision) == (1, True)


def test_remote_result_rejects_a_fixed_marker_when_run_expects_a_nonce():
    result = ExecutionResult(stdout=f"{_REMOTE_RC_MARKER}=0\n")
    result._remote_marker = f"{_REMOTE_RC_MARKER}_this_run_nonce"
    assert Executor._remote_result_from_output(result) == (-1, False)
    result.stdout += f"{result._remote_marker}=1\n"
    assert Executor._remote_result_from_output(result) == (1, True)
    assert Executor._strip_remote_marker(result.stdout, result._remote_marker) == (
        f"{_REMOTE_RC_MARKER}=0")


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


def test_user_interruption_during_preflight_propagates_without_fallback(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    monkeypatch.setattr(ex, "_execute", lambda *a, **k: pytest.fail("must not fall back locally"))
    with pytest.raises(KeyboardInterrupt):
        ex._run_remote_pytest("python -m pytest", tmp_path, "T1")


def test_user_interruption_during_stage_cleans_remote_directory(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    cleaned = []
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: cleaned.append(a[0]))
    with pytest.raises(KeyboardInterrupt):
        ex._run_remote_pytest("python -m pytest", tmp_path, "T1")
    assert len(cleaned) == 1


def test_user_interruption_during_copyback_cleans_remote_directory(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_remote_run_process", lambda *a, **k: _remote_exit(0))
    monkeypatch.setattr(ex, "_remote_copy_back_outputs",
                        lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    cleaned = []
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: cleaned.append(a[0]))
    with pytest.raises(KeyboardInterrupt):
        ex._run_remote_pytest("python -m pytest", tmp_path, "T1")
    assert len(cleaned) == 1


def test_remote_worktree_rewrite_respects_path_component_boundary(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    workspace = tmp_path / "worktree"
    sibling = tmp_path / "worktree-sibling"
    command = f"cd {workspace} && python -m pytest --rootdir {sibling}"
    command += (f"; cd {workspace}/subdir && pytest test_ok.py"
                f"; pytest {workspace}/tests/test_ok.py")
    monkeypatch.setattr(ex, "_remote_preflight", lambda *a, **k: (1.0, 8))
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    seen = {}
    original = ex._remote_pytest_command

    def capture(remote_dir, remote_command, marker=_REMOTE_RC_MARKER):
        seen["remote_dir"] = remote_dir
        seen["command"] = remote_command
        return original(remote_dir, remote_command, marker)

    monkeypatch.setattr(ex, "_remote_pytest_command", capture)
    monkeypatch.setattr(ex, "_remote_run_process", lambda *a, **k: _remote_exit(0))
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)
    ex._run_remote_pytest(command, workspace, "T1")
    assert f"cd {seen['remote_dir']}/subdir &&" in seen["command"]
    assert f"pytest {seen['remote_dir']}/tests/test_ok.py" in seen["command"]
    assert str(sibling) in seen["command"]
    assert f"cd {workspace} &&" not in seen["command"]


def test_remote_timeout_budget_is_shared_across_phases(tmp_path, monkeypatch):
    import tools.auto.executor as executor_module

    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp",
                       timeout_sec=10)
    now = [100.0]
    monkeypatch.setattr(executor_module.time, "monotonic", lambda: now[0])
    def preflight(*_a, **_k):
        now[0] += 3
        return (1.0, 8)
    stage_timeouts = []
    def stage(*_a, **kwargs):
        stage_timeouts.append(kwargs.get("timeout"))
        now[0] += 2
    run_timeouts = []
    def run(*_a, **kwargs):
        run_timeouts.append(kwargs.get("timeout"))
        return _remote_exit(0)
    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage", stage)
    monkeypatch.setattr(ex, "_remote_run_process", run)
    copyback_timeouts = []
    monkeypatch.setattr(ex, "_remote_copy_back_outputs",
                        lambda *a, **k: copyback_timeouts.append(k.get("timeout"))
                        or ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)
    ex._run_remote_pytest("python -m pytest", tmp_path, "T1")
    assert stage_timeouts == [pytest.approx(7)]
    assert run_timeouts == [pytest.approx(5)]
    assert copyback_timeouts == [pytest.approx(5)]


@pytest.mark.parametrize("elapsed", [4.0, 10.0])
def test_remote_fallback_uses_only_remaining_budget(tmp_path, monkeypatch, elapsed):
    """A failed remote attempt must not restart the local pytest timeout."""
    import tools.auto.executor as executor_module

    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp",
                       timeout_sec=10)
    now = [100.0]
    monkeypatch.setattr(executor_module.time, "monotonic", lambda: now[0])

    def failed_attempt(*args, **kwargs):
        now[0] += elapsed
        return "skip", "remote pytest timed out", None

    monkeypatch.setattr(ex, "_try_remote_host", failed_attempt)
    monkeypatch.setattr(ex, "_preflight_remote_host",
                        lambda *a, **k: {"decision": "use", "reason": ""})
    calls = []

    def execute(command, **kwargs):
        calls.append(kwargs.get("_timeout"))
        return ExecutionResult(exit_code=0)

    monkeypatch.setattr(ex, "_execute", execute)
    result = ex._run_remote_pytest("python -m pytest", tmp_path, "T1")
    if elapsed < 10:
        assert calls == [pytest.approx(10 - elapsed)]
        assert result.exit_code == 0
    else:
        assert calls == []
        assert result.timed_out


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
    assert any("/tmp/run_a.jan_remote_pytest_baseline.json" in c for c in cmds)
    assert all("run_b" not in c for c in cmds)


# ── 11. remote run reuses the executor's bounded capture machinery ────────────

def test_remote_run_process_uses_execute_bounded_capture(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp")
    seen = {}
    monkeypatch.setattr(ex, "_execute",
                        lambda cmd, **kw: seen.update(kw) or _remote_exit(0))
    result = ex._remote_run_process(["ssh", "-T", "hp", "cmd"], "ssh -T hp cmd",
                                    cwd=tmp_path, task_id="T1", timeout=7,
                                    marker=f"{_REMOTE_RC_MARKER}_nonce")
    assert seen.get("_shell") is False              # not a shell string — bounded capture still applies
    assert seen.get("_argv") == ["ssh", "-T", "hp", "cmd"]
    assert seen.get("_timeout") == 7
    assert seen.get("_tail_capture") is True
    assert result._remote_marker == f"{_REMOTE_RC_MARKER}_nonce"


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


def test_remote_stage_shares_remaining_budget_between_archive_and_transfer(tmp_path, monkeypatch):
    import tools.auto.executor as executor_module

    repo = _repo(tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    ex = make_executor(repo, pytest_remote=True, pytest_remote_host="ssh@hp")
    now = [50.0]
    monkeypatch.setattr(executor_module.time, "monotonic", lambda: now[0])
    archive_timeouts = []

    def fake_run(*_args, timeout=None, **_kwargs):
        archive_timeouts.append(timeout)
        now[0] += 3
        return type("Proc", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    transfer_timeouts = []
    monkeypatch.setattr(executor_module.subprocess, "run", fake_run)
    monkeypatch.setattr(ex, "_execute", lambda _cmd, **kwargs:
                        transfer_timeouts.append(kwargs["_timeout"])
                        or ExecutionResult(exit_code=0))
    ex._remote_stage(ws, "/tmp/run_abc", "T1", 10)
    assert archive_timeouts == [10]
    assert transfer_timeouts == [pytest.approx(7)]


@pytest.mark.parametrize("interrupt", [False, True])
def test_remote_copyback_reaps_ssh_on_timeout_or_interrupt(tmp_path, monkeypatch, interrupt):
    import subprocess
    import tools.auto.executor as executor_module

    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="hp8.local")
    waited = []
    killed = []

    class FakeProcess:
        returncode = -1
        pid = 123456
        def wait(self, timeout=None):
            waited.append(timeout)
            if interrupt and timeout is not None:
                raise KeyboardInterrupt()
            if timeout is None:
                return 0
            raise subprocess.TimeoutExpired("ssh", timeout)

    monkeypatch.setattr(executor_module.subprocess, "Popen",
                        lambda *_a, **_k: FakeProcess())
    monkeypatch.setattr(executor_module, "_kill_process_group", lambda proc: killed.append(proc.pid))
    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            ex._remote_copy_back_outputs("/tmp/run_abc", tmp_path, "T1", timeout=4)
    else:
        copied, deleted, error = ex._remote_copy_back_outputs(
            "/tmp/run_abc", tmp_path, "T1", timeout=4)
        assert copied == deleted == []
        assert "time budget" in error
    assert waited == [4, None]
    assert killed == [123456]
    assert executor_module._ACTIVE_PROC is None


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


@pytest.mark.parametrize("value", ["abc", "nan", "inf", "-inf"])
def test_malformed_load_cap_falls_back_to_default(tmp_path, value):
    ex = make_executor(tmp_path, pytest_remote_max_load_per_cpu=value)
    assert ex._pytest_remote_max_load_per_cpu == 0.75


def test_remote_settings_default_to_disabled(tmp_path):
    ex = make_executor(tmp_path)
    assert ex._pytest_remote is False
    assert ex._pytest_remote_host == ""
    assert ex._pytest_remote_tmp == "/tmp"
    assert ex._pytest_remote_max_load_per_cpu == 0.75
    assert ex._pytest_remote_python == "python3"
    assert ex._pytest_remote_activate == ""


# ── 14. ordered remote host failover (327) ─────────────────────────────────────
#
# RUN-327 adds an ordered host pool: each host owns its SSH destination, temp
# root, load threshold, Python and activation command. A host whose own
# preflight reports it overloaded or unavailable is skipped, the next host is
# tried with that host's own settings, and pytest runs locally only after no
# configured host can complete the run. A valid completed pytest result (pass
# or fail) stops the failover. The remote operation budget is shared across
# candidate attempts.

def _pool_vm1() -> RemotePytestHost:
    return RemotePytestHost(alias="vm1", host="hp8.local", remote_tmp="/tmp",
                            max_load_per_cpu=0.75,
                            remote_python="/p1/venv/bin/python",
                            remote_activate="source /p1/venv/bin/activate")


def _pool_vm2() -> RemotePytestHost:
    return RemotePytestHost(alias="vm2", host="hp9.local", remote_tmp="/scratch/pytest",
                            max_load_per_cpu=0.90,
                            remote_python="/p2/venv/bin/python3",
                            remote_activate="source /p2/venv/bin/activate")


def test_327_legacy_single_host_still_forms_one_candidate(tmp_path):
    ex = make_executor(_repo(tmp_path), pytest_remote=True, pytest_remote_host="ssh@hp",
                       pytest_remote_python="/p/venv/bin/python")
    assert len(ex._pytest_hosts) == 1
    host = ex._pytest_hosts[0]
    assert host.host == "ssh@hp"
    assert host.remote_python == "/p/venv/bin/python"
    assert host.remote_tmp == "/tmp"


def test_327_empty_pool_and_no_host_degrades_to_local(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True)
    assert ex._pytest_hosts == ()
    # No configured host at all → the same pytest command runs locally.
    local = []
    monkeypatch.setattr(ex, "_execute_local_pytest",
                        lambda command, *, cwd, task_id, _timeout=None:
                        local.append(command) or ExecutionResult(exit_code=0, task_id=task_id))
    r = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")
    assert len(local) == 1
    assert r.passed


def test_327_overloaded_first_host_skips_to_second_with_its_settings(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True,
                       pytest_remote_hosts=(_pool_vm1(), _pool_vm2()))
    preflighted = []
    staged, run_argv, cleaned = [], [], []

    def preflight(workspace, task_id, timeout):
        preflighted.append(ex._pytest_remote_host)
        if ex._pytest_remote_host == "hp8.local":
            return (8.0, 8)                 # 1.0 > 0.75 → overloaded vm1
        return (1.0, 8)                     # 0.125 < 0.90 → healthy vm2

    def stage(workspace, remote_dir, task_id, timeout):
        staged.append((ex._pytest_remote_host, remote_dir))

    def run_process(argv, shell_cmd, **kwargs):
        run_argv.append((argv, shell_cmd))
        return _remote_exit(0, out="2 passed\n")

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage", stage)
    monkeypatch.setattr(ex, "_remote_run_process", run_process)
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: cleaned.append(a))
    r = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    assert r.passed and r.exit_code == 0
    # vm1 was preflighted first, then vm2 — the configured order is preserved.
    assert preflighted == ["hp8.local", "hp9.local"]
    # Only the second, healthy host was staged and ran.
    assert len(staged) == 1
    assert staged[0][0] == "hp9.local"
    assert staged[0][1].startswith("/scratch/pytest/")
    assert "retried locally" not in (r.stdout + r.stderr)
    # The attempt used vm2's own SSH destination, Python and activation command.
    argv, shell = run_argv[0]
    assert argv[0:3] == ["ssh", "-T", "hp9.local"]
    assert "hp8.local" not in shell and "hp8.local" not in argv[3]
    assert "/p2/venv/bin/python3" in argv[3]
    assert "source /p2/venv/bin/activate" in argv[3]
    assert "/p1/venv/bin/python" not in argv[3]


def test_327_unavailable_first_host_falls_to_second(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True,
                       pytest_remote_hosts=(_pool_vm1(), _pool_vm2()))
    preflighted = []
    staged = []

    def preflight(workspace, task_id, timeout):
        preflighted.append(ex._pytest_remote_host)
        if ex._pytest_remote_host == "hp8.local":
            return None                     # ssh unavailable / preflight failed
        return (1.0, 8)

    def stage(workspace, remote_dir, task_id, timeout):
        staged.append(ex._pytest_remote_host)

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage", stage)
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: _remote_exit(0, out="1 passed\n"))
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)
    r = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    assert r.passed
    assert preflighted == ["hp8.local", "hp9.local"]
    assert staged == ["hp9.local"]


def test_327_staging_failure_cleans_up_and_continues_to_next_host(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True,
                       pytest_remote_hosts=(_pool_vm1(), _pool_vm2()))
    preflighted, staged, cleaned, run_argv = [], [], [], []

    def preflight(workspace, task_id, timeout):
        preflighted.append(ex._pytest_remote_host)
        return (1.0, 8)

    def stage(workspace, remote_dir, task_id, timeout):
        staged.append((ex._pytest_remote_host, remote_dir))
        if ex._pytest_remote_host == "hp8.local":
            raise _RemoteInfraError("scp: no such file or directory")

    def run_process(argv, shell_cmd, **kwargs):
        run_argv.append(shell_cmd)
        return _remote_exit(0, out="2 passed\n")

    def cleanup(remote_dir, workspace, task_id):
        cleaned.append((ex._pytest_remote_host, remote_dir))

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage", stage)
    monkeypatch.setattr(ex, "_remote_run_process", run_process)
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", cleanup)
    r = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    assert r.passed
    assert preflighted == ["hp8.local", "hp9.local"]
    # vm1's unique staging directory was cleaned up, then vm2 was staged and
    # ran; each host's staging directory was cleaned exactly once.
    assert [entry[0] for entry in cleaned] == ["hp8.local", "hp9.local"]
    assert cleaned[0][1].startswith("/tmp/")
    assert cleaned[1][1].startswith("/scratch/pytest/")
    # vm1's cleanup happened before vm2 was staged (both used their own dirs).
    assert staged[0] == ("hp8.local", cleaned[0][1])
    assert staged[1] == ("hp9.local", cleaned[1][1])
    # vm1's settings did not leak into vm2's command.
    assert "/p2/venv/bin/python3" in run_argv[0]
    assert "/p1/venv/bin/python" not in run_argv[0]


def test_327_valid_failure_on_first_host_stops_failover(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True,
                       pytest_remote_hosts=(_pool_vm1(), _pool_vm2()))
    preflighted = []
    local = []

    def preflight(workspace, task_id, timeout):
        preflighted.append(ex._pytest_remote_host)
        return (1.0, 8)

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: _remote_exit(1, err="FAILED tests/test_fail.py::test_fail\n"))
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_execute_local_pytest",
                        lambda command, *, cwd, task_id, _timeout=None:
                        local.append(command) or ExecutionResult(exit_code=0, task_id=task_id))
    r = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    # A real pytest failure is a failure — it must not be hidden by trying vm2
    # or rerunning locally.
    assert r.exit_code == 1 and not r.passed
    assert "FAILED tests/test_fail.py::test_fail" in r.stderr
    assert preflighted == ["hp8.local"]
    assert local == []
    assert "retried locally" not in (r.stdout + r.stderr)


def test_327_all_hosts_overloaded_runs_locally_once_with_reason(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True,
                       pytest_remote_hosts=(_pool_vm1(), _pool_vm2()))
    local = []

    preflighted = []

    def preflight(workspace, task_id, timeout):
        preflighted.append(ex._pytest_remote_host)
        return (8.0, 8)                     # overloaded for both hosts

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_execute_local_pytest",
                        lambda command, *, cwd, task_id, _timeout=None:
                        local.append(command) or ExecutionResult(exit_code=0, task_id=task_id))
    r = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    assert r.passed
    assert len(local) == 1
    combined = r.stdout + r.stderr
    assert "retried locally" in combined
    # The fallback names each skipped candidate and why.
    assert "vm1" in combined and "vm2" in combined
    assert "remote host overloaded" in combined
    assert preflighted == ["hp8.local", "hp9.local"]
    assert [(item["host"], item["decision"]) for item in r._remote_preflight] == [
        ("vm1", "skip"), ("vm2", "skip")
    ]


def test_judge_dispatch_preflights_pool_and_uses_least_loaded_host(tmp_path, monkeypatch):
    """Judge balancing checks every VM first, then stages only the least-loaded eligible one."""
    ex = make_executor(
        _repo(tmp_path), pytest_remote=True,
        pytest_remote_hosts=(_pool_vm1(), _pool_vm2()),
        pytest_remote_least_loaded=True,
    )
    events = []

    def preflight(workspace, task_id, timeout):
        host = ex._pytest_remote_host
        events.append(("preflight", host))
        return (6.0, 8) if host == "hp8.local" else (1.6, 8)

    def stage(workspace, remote_dir, task_id, timeout):
        events.append(("stage", ex._pytest_remote_host))

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage", stage)
    monkeypatch.setattr(ex, "_remote_run_process", lambda *a, **k: _remote_exit(0))
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)

    result = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    assert result.passed and result._remote_host_label == "vm2"
    assert events == [
        ("preflight", "hp8.local"), ("preflight", "hp9.local"),
        ("stage", "hp9.local"),
    ]
    assert [(item["host"], item["load_per_cpu"], item["decision"])
            for item in result._remote_preflight] == [
        ("vm1", 0.75, "use"), ("vm2", 0.2, "use"),
    ]


def test_judge_balanced_pool_skips_rebooting_host_and_uses_reachable_host(tmp_path, monkeypatch):
    """An SSH/Python preflight failure skips that VM and dispatches to another."""
    ex = make_executor(
        _repo(tmp_path), pytest_remote=True,
        pytest_remote_hosts=(_pool_vm1(), _pool_vm2()),
        pytest_remote_least_loaded=True,
    )
    preflighted, staged = [], []

    def preflight(workspace, task_id, timeout):
        host = ex._pytest_remote_host
        preflighted.append(host)
        if host == "hp8.local":
            return None  # SSH/Python preflight fails while the VM is rebooting.
        return (3.2, 8)

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage",
                        lambda *a, **k: staged.append(ex._pytest_remote_host))
    monkeypatch.setattr(ex, "_remote_run_process", lambda *a, **k: _remote_exit(0))
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)

    result = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    assert result.passed and result._remote_host_label == "vm2"
    assert preflighted == ["hp8.local", "hp9.local"]
    assert staged == ["hp9.local"]
    assert [(item["host"], item["python_check"], item["decision"])
            for item in result._remote_preflight] == [
        ("vm1", "unverified", "skip"), ("vm2", "passed", "use"),
    ]


def test_judge_balanced_failover_uses_saved_preflights_once(tmp_path, monkeypatch):
    """A staging failure tries the next ranked VM without a second load probe."""
    ex = make_executor(
        _repo(tmp_path), pytest_remote=True,
        pytest_remote_hosts=(_pool_vm1(), _pool_vm2()),
        pytest_remote_least_loaded=True,
    )
    preflighted, staged = [], []

    def preflight(workspace, task_id, timeout):
        host = ex._pytest_remote_host
        preflighted.append(host)
        return (4.0, 8) if host == "hp8.local" else (0.8, 8)

    def stage(workspace, remote_dir, task_id, timeout):
        host = ex._pytest_remote_host
        staged.append(host)
        if host == "hp9.local":
            raise _RemoteInfraError("staging unavailable")

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage", stage)
    monkeypatch.setattr(ex, "_remote_run_process", lambda *a, **k: _remote_exit(0))
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)

    result = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    assert result.passed and result._remote_host_label == "vm1"
    assert preflighted == ["hp8.local", "hp9.local"]
    assert staged == ["hp9.local", "hp8.local"]


def test_judge_balanced_pool_falls_back_locally_when_all_hosts_are_overloaded(tmp_path, monkeypatch):
    ex = make_executor(
        _repo(tmp_path), pytest_remote=True,
        pytest_remote_hosts=(_pool_vm1(), _pool_vm2()),
        pytest_remote_least_loaded=True,
    )
    preflighted, staged, local = [], [], []

    def preflight(workspace, task_id, timeout):
        preflighted.append(ex._pytest_remote_host)
        return (16.0, 8)  # 2.0 load per CPU exceeds both profiles' limits.

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage",
                        lambda *a, **k: staged.append(ex._pytest_remote_host))
    monkeypatch.setattr(ex, "_execute_local_pytest",
                        lambda command, *, cwd, task_id, _timeout=None:
                        local.append(command) or ExecutionResult(exit_code=0, task_id=task_id))

    result = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    assert result.passed
    assert preflighted == ["hp8.local", "hp9.local"]
    assert staged == [] and len(local) == 1
    assert [(item["host"], item["decision"]) for item in result._remote_preflight] == [
        ("vm1", "skip"), ("vm2", "skip"),
    ]


def test_judge_rechecks_unavailable_host_on_later_cell(tmp_path, monkeypatch):
    ex = make_executor(
        _repo(tmp_path), pytest_remote=True,
        pytest_remote_hosts=(_pool_vm1(), _pool_vm2()),
        pytest_remote_least_loaded=True,
    )
    counts = {"hp8.local": 0, "hp9.local": 0}
    staged, local = [], []

    def preflight(workspace, task_id, timeout):
        host = ex._pytest_remote_host
        counts[host] += 1
        if counts[host] == 1:
            return None  # The host is rebooting during the first cell.
        return (1.0, 8)

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage",
                        lambda *a, **k: staged.append(ex._pytest_remote_host))
    monkeypatch.setattr(ex, "_remote_run_process", lambda *a, **k: _remote_exit(0))
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_execute_local_pytest",
                        lambda command, *, cwd, task_id, _timeout=None:
                        local.append(command) or ExecutionResult(exit_code=0, task_id=task_id))

    first = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "cell-1")
    second = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "cell-2")

    assert first.passed and "retried locally" in first.stdout
    assert second.passed and second._remote_host_label == "vm1"
    assert counts == {"hp8.local": 2, "hp9.local": 2}
    assert len(local) == 1 and staged == ["hp8.local"]


def test_regular_remote_pytest_keeps_configured_failover_order(tmp_path, monkeypatch):
    """Least-loaded selection is opt-in; regular pytest retains ordered dispatch."""
    ex = make_executor(_repo(tmp_path), pytest_remote=True,
                       pytest_remote_hosts=(_pool_vm1(), _pool_vm2()))
    staged = []

    def preflight(workspace, task_id, timeout):
        return (6.0, 8) if ex._pytest_remote_host == "hp8.local" else (1.6, 8)

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage",
                        lambda *a, **k: staged.append(ex._pytest_remote_host))
    monkeypatch.setattr(ex, "_remote_run_process", lambda *a, **k: _remote_exit(0))
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)

    result = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    assert result.passed and result._remote_host_label == "vm1"
    assert staged == ["hp8.local"]


def test_327_overloaded_hp8_and_unavailable_hp_uz_fall_back_locally(tmp_path, monkeypatch):
    """An overloaded first VM and unreachable second VM never start remote pytest."""
    ex = make_executor(_repo(tmp_path), pytest_remote=True,
                       pytest_remote_hosts=(_pool_vm1(), _pool_vm2()))
    preflighted, staged, remote_runs, local = [], [], [], []

    def preflight(workspace, task_id, timeout):
        host = ex._pytest_remote_host
        preflighted.append(host)
        if host == "hp8.local":
            return (32.0, 16)  # load 2.0 per CPU exceeds vm1's configured 0.75
        return None  # hp-uz.local is unreachable

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage",
                        lambda *a, **k: staged.append(ex._pytest_remote_host))
    monkeypatch.setattr(ex, "_remote_run_process",
                        lambda *a, **k: remote_runs.append(ex._pytest_remote_host))
    monkeypatch.setattr(ex, "_execute_local_pytest",
                        lambda command, *, cwd, task_id, _timeout=None:
                        local.append(command) or ExecutionResult(exit_code=0, task_id=task_id))

    result = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    assert result.passed
    assert preflighted == ["hp8.local", "hp9.local"]
    assert staged == [] and remote_runs == []
    assert len(local) == 1
    assert "vm1: remote host overloaded" in result.stdout
    assert "vm2: SSH preflight failed" in result.stdout
    assert [(item["host"], item["decision"]) for item in result._remote_preflight] == [
        ("vm1", "skip"), ("vm2", "skip")
    ]


def test_327_next_pytest_invocation_rechecks_hosts_after_local_fallback(tmp_path, monkeypatch):
    ex = make_executor(_repo(tmp_path), pytest_remote=True,
                       pytest_remote_hosts=(_pool_vm1(), _pool_vm2()))
    preflighted, local = [], []

    def preflight(workspace, task_id, timeout):
        host = ex._pytest_remote_host
        preflighted.append(host)
        # Both hosts are busy on the first pytest invocation, then vm1 clears.
        return (8.0, 8) if len(preflighted) <= 2 else (1.0, 8)

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_remote_run_process", lambda *a, **k: _remote_exit(0))
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_execute_local_pytest",
                        lambda command, *, cwd, task_id, _timeout=None:
                        local.append(command) or ExecutionResult(exit_code=0, task_id=task_id))

    first = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")
    second = ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T2")

    assert first.passed and "retried locally" in first.stdout
    assert first._remote_preflight[0]["decision"] == "skip"
    assert second.passed and second._remote_host_label == "vm1"
    assert preflighted == ["hp8.local", "hp9.local", "hp8.local"]
    assert len(local) == 1


def test_327_remote_budget_is_shared_across_candidates(tmp_path, monkeypatch):
    import tools.auto.executor as executor_module

    ex = make_executor(_repo(tmp_path), pytest_remote=True, timeout_sec=10,
                       pytest_remote_hosts=(_pool_vm1(), _pool_vm2()))
    now = [100.0]
    monkeypatch.setattr(executor_module.time, "monotonic", lambda: now[0])
    stage_timeouts, run_timeouts = [], []

    def preflight(workspace, task_id, timeout):
        if ex._pytest_remote_host == "hp8.local":
            now[0] += 4                     # vm1 consumes 4 s of the shared budget
            return (8.0, 8)                 # overloaded → skipped
        return (1.0, 8)

    def stage(workspace, remote_dir, task_id, timeout):
        stage_timeouts.append(timeout)
        now[0] += 2

    def run_process(argv, shell_cmd, **kwargs):
        run_timeouts.append(kwargs.get("timeout"))
        return _remote_exit(0)

    monkeypatch.setattr(ex, "_remote_preflight", preflight)
    monkeypatch.setattr(ex, "_remote_stage", stage)
    monkeypatch.setattr(ex, "_remote_run_process", run_process)
    monkeypatch.setattr(ex, "_remote_copy_back_outputs", lambda *a, **k: ([], [], ""))
    monkeypatch.setattr(ex, "_remote_cleanup", lambda *a, **k: None)
    ex._run_remote_pytest("python -m pytest tests -q", tmp_path, "T1")

    # vm1 spent 4 of the 10 s budget; vm2 does not receive a fresh full budget.
    assert stage_timeouts == [pytest.approx(6)]
    assert run_timeouts == [pytest.approx(4)]
