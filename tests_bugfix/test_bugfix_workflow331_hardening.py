"""WORKFLOW-331 regression guards for bounded scoring and observer resume."""

from __future__ import annotations

import json
import os
import sys
import time

import pytest


def _sandbox_supported():
    try:
        from tools.contest.isolation import SandboxIsolationPolicy
        return SandboxIsolationPolicy.discover().runtime_supported()
    except Exception:  # noqa: BLE001 — no boundary means no probe execution
        return False


requires_sandbox = pytest.mark.skipif(
    not _sandbox_supported(), reason="requires a working bubblewrap runtime")

from tools.contest import blackbox_observer as bo
from tools.contest import interface_check as ic
from tools.contest import target_profile
from tools.contest.target_profile import TargetConfigError

# Reuse the repository's offline target/round builders instead of duplicating
# their fixture setup in the historical-regression tier.
from tests.test_contest_blackbox_observer_330 import _approve, _auto_inputs
from tests.test_contest_harvest import _accepting, _make_repo, _worktree
import tools.contest.harvest as harvest_mod


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_timed_out_command_returns_when_detached_child_keeps_output_open(tmp_path):
    """A setsid child holding inherited output cannot hang timeout cleanup."""
    pid_file = tmp_path / "detached-child.pid"
    child_code = "import time; time.sleep(30)"
    parent_code = (
        "import pathlib, subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', sys.argv[2]], "
        "start_new_session=True); "
        "pathlib.Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(30)"
    )
    started = time.monotonic()
    result = target_profile.run_command(
        [sys.executable, "-c", parent_code, str(pid_file), child_code],
        tmp_path, budget_sec=0.3)

    try:
        assert result.status == "TIMEOUT"
        assert time.monotonic() - started < 4
    finally:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), 9)
            except ProcessLookupError:
                pass


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_timeout_cleanup_survives_group_signal_permission_error(tmp_path, monkeypatch):
    def deny_group_signal(_pid, _sig):
        raise PermissionError("simulated group signal denial")

    monkeypatch.setattr(target_profile.os, "killpg", deny_group_signal)
    result = target_profile.run_command(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        tmp_path, budget_sec=0.2)

    assert result.status == "TIMEOUT"


def test_terminate_group_never_uses_an_unbounded_wait(monkeypatch):
    class NeverReaped:
        pid = 123456

        def __init__(self):
            self.wait_timeouts = []

        def wait(self, timeout=None):
            self.wait_timeouts.append(timeout)
            if timeout is None:
                raise AssertionError("cleanup attempted an unbounded wait")
            raise target_profile.subprocess.TimeoutExpired("fake", timeout)

        def terminate(self):
            pass

        def kill(self):
            pass

    process = NeverReaped()

    def deny_group_signal(*_args):
        raise PermissionError("denied")

    monkeypatch.setattr(target_profile.os, "killpg", deny_group_signal)

    target_profile._terminate_group(process)

    assert process.wait_timeouts == [0.5, 0.5, 0.5]


def test_pinned_blob_spawn_error_is_normalized(tmp_path, monkeypatch):
    monkeypatch.setattr(target_profile, "_commit_mode", lambda *_args: "100644")

    def fail_git(*_args, **_kwargs):
        raise OSError("simulated git spawn failure")

    monkeypatch.setattr(target_profile.subprocess, "run", fail_git)
    with pytest.raises(TargetConfigError, match="cannot read HEAD:tests/test_x.py"):
        target_profile.pinned_bytes(tmp_path, "HEAD", "tests/test_x.py")


def test_harvest_turns_target_git_spawn_failure_into_rework(tmp_path, monkeypatch):
    """A pinned-blob process failure is a named refusal, not a harness crash."""
    repo, _base = _make_repo(tmp_path)
    wt = _worktree(repo, _base, tmp_path)
    ticket = repo / "epic-tasks" / "01-r1.md"
    _accepting(wt)

    def failed_score(*_args, **_kwargs):
        raise TargetConfigError("cannot read HEAD:tests/test_claim.py: git unavailable")

    monkeypatch.setattr(harvest_mod, "judge_worktree", failed_score)
    result = harvest_mod.harvest(wt, ticket, profile=object())

    assert result.verdict == "REWORK"
    assert any("cannot score selected tests" in reason.text
               for reason in result.reasons)
    assert result.facts["tests_run"] == "NOT RUN"


@requires_sandbox
def test_probe_timeout_keeps_partial_stdout_and_stderr(tmp_path):
    candidate_root = tmp_path / "candidate"
    candidate_root.mkdir()
    probe = {
        "id": "partial-timeout",
        "argv": [sys.executable, "-c",
                 "import sys, time; print('stdout-before-timeout', flush=True); "
                 "print('stderr-before-timeout', file=sys.stderr, flush=True); "
                 "time.sleep(30)"],
        "timeout_sec": 0.2,
        "needs_port": False,
        "checks": [{"id": "c", "expectation": "", "acceptance_ids": []}],
    }

    # Probe results now live outside the candidate input tree.  Keep scratch
    # beside the candidate so the isolation boundary can mount it writable
    # without making candidate-controlled paths writable.
    result = ic.run_probe(
        probe, candidate_root, scratch_root=tmp_path / "scratch")

    assert result["status"] == "ERROR"
    assert "stdout-before-timeout" in result["stdout"]
    assert "stderr-before-timeout" in result["stderr"]


def test_observer_state_roundtrip_preserves_blackbox_status(tmp_path):
    expected = [{"candidate": "c1", "sha": "a" * 40, "status": "PASS",
                 "packs": {"digest-1": "PASS"}}]
    bo._write_state(tmp_path, bo.ObserverState(blackbox_status=expected))

    restored = bo._read_state(tmp_path)

    assert restored.blackbox_status == expected


@pytest.mark.parametrize("change", ["routes", "collect"])
def test_same_observer_rechecks_pinned_inputs_before_blackbox(
        tmp_path, monkeypatch, change):
    observer, target, base, _state_path, acceptance, _private, _log = _auto_inputs(tmp_path)
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    _approve(observer, target, base, acceptance)

    if change == "routes":
        observer.inputs.routes = tuple(reversed(observer.inputs.routes))
    else:
        artifact = observer.inputs.collect_dir / "artifact.json"
        data = json.loads(artifact.read_text())
        data["modules"][0]["public_symbols"][0]["name"] = "changed_after_preflight"
        artifact.write_text(json.dumps(data))

    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return {"status": "RUN", "comparison": {"candidates": []}}

    monkeypatch.setattr(ic, "run_blackbox", fake_run)
    observer.step()

    assert observer.state.stage == bo.STAGE_NOT_RUN
    assert "changed" in observer.state.reason.lower()
    assert calls == []
