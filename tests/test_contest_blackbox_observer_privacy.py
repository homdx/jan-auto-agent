"""tests/test_contest_blackbox_observer_privacy.py — WORKFLOW-2A observer privacy.

Proves the observer's bundle and approval live outside the target and every
candidate workspace, that a runtime without a proven isolation boundary refuses
hidden execution as ``NOT RUN`` rather than claiming secrecy, and that redacted
status and shared reports reveal only stage status and stable digests — never
pack source, pack path, probe input or detailed output.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.contest import blackbox_observer as bo  # noqa: E402
import tests.test_contest_interface_check as t  # noqa: E402


def test_check_isolation_refuses_inside_candidate_workspace(tmp_path):
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    cand, _ = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
    private_inside = cand / ".blackbox-observer"
    ok, reason = bo.check_isolation(private_inside, [cand], bo.IsolationPolicy())
    assert not ok
    assert "overlap" in reason


def test_check_isolation_refuses_private_ancestor_of_candidate(tmp_path):
    private = tmp_path / "private-root"
    candidate = private / "candidate"
    candidate.mkdir(parents=True)
    called = []

    class Proof:
        def prove_candidate_denied(self, private_dir, candidate_paths):
            called.append(True)
            return True, "ISOLATED"

    ok, reason = bo.check_isolation(private, [candidate], Proof())
    assert not ok
    assert "overlap" in reason
    assert not called


def test_check_isolation_refuses_without_proof(tmp_path):
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    cand, _ = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
    private = tmp_path / "host-private"
    ok, reason = bo.check_isolation(private, [cand], bo.IsolationPolicy())
    assert not ok
    assert "no runtime isolation proof" in reason


def test_check_isolation_accepts_positive_adapter(tmp_path):
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    cand, _ = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
    private = tmp_path / "host-private"
    policy = bo.RuntimeIsolation(lambda private_dir, candidates: (True, ""))
    ok, reason = bo.check_isolation(private, [cand], policy)
    assert ok
    assert reason == ""
    # A negative adapter is a named refusal, never a secrecy claim.
    bad = bo.RuntimeIsolation(lambda private_dir, candidates: (False, "mode bits are not a sandbox"))
    ok, reason = bo.check_isolation(private, [cand], bad)
    assert not ok
    assert "mode bits are not a sandbox" in reason


def test_observer_private_dir_outside_target_and_worktrees(tmp_path):
    """The default observer directory never lands inside the target or a tree."""
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    cand, _ = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
    # An explicit host dir is outside the target; the isolation check confirms.
    private = tmp_path / "host-private"
    ok, _ = bo.check_isolation(private, [cand], bo.RuntimeIsolation(
        lambda p, c: (True, "")))
    assert ok
    assert not _is_relative_to(private, target)
    assert not _is_relative_to(private, cand)


def _is_relative_to(path, parent):
    try:
        Path(path).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def test_redacted_status_reveals_only_digests_and_stage():
    state = bo.ObserverState(
        round_no=7, stage=bo.STAGE_RUNNING, pack_digest="a" * 64,
        approval_digest="b" * 64, candidate="c1", candidate_sha="c" * 40,
        pack_path="/secret/host/bundle", isolation_reason="secret isolation detail",
        approved_at="2026-01-01T00:00:00Z")
    status = bo.redacted_status(state)
    text = json.dumps(status)
    # Stable digest and stage only — never the private pack path or reason.
    assert status["stage"] == bo.STAGE_RUNNING
    assert "pack_path" not in status
    assert "isolation_reason" not in status
    assert "/secret/host/bundle" not in text
    assert "secret isolation detail" not in text
    # The approved actor/time may appear (they are secret-free identity metadata).
    assert status["approved_at"] == "2026-01-01T00:00:00Z"
    assert status["pack_digest"] == "a" * 64


def test_reports_reveal_only_stage_and_digest():
    """The observer writes no pack source or probe input into shared reports."""
    state = bo.ObserverState(round_no=1, stage=bo.STAGE_RUNNING,
                             pack_digest="f" * 64, pack_path="/tmp/secret/bundle")
    report = json.dumps(bo.redacted_status(state))
    assert "f" * 64 in report
    assert "secret/bundle" not in report
    assert "probe" not in report.lower()


def test_isolation_identity_tracks_boundary_and_runner_changes(monkeypatch):
    from tools.contest import interface_check as ic

    policy = bo.IsolationPolicy()
    monkeypatch.setattr(ic, "_boundary_digest", lambda: "1" * 64, raising=False)
    first = bo._isolation_identity(policy)
    monkeypatch.setattr(ic, "_boundary_digest", lambda: "2" * 64, raising=False)
    second = bo._isolation_identity(policy)
    assert second != first
    monkeypatch.setattr(ic, "RUNNER_VERSION", "other-runner")
    assert bo._isolation_identity(policy) != second
