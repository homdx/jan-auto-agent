"""tests/test_contest_blackbox_rework.py — WORKFLOW-2A observer rework.

A reproducible approved FAIL mapped to an Acceptance ID sends one sanitized
rework prompt to that candidate only; ERROR, NOT RUN, a timeout, malformed
output and an ambiguous Acceptance mapping never trigger candidate rework.  The
runner rework queue is idempotent and digest-bound: a stale request or an
unchanged SHA cannot trigger an endless retry, and the budget cannot be spent
twice.  A pack correction after a result creates a new digest that requires
fresh review and approval.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.contest import blackbox_observer as bo  # noqa: E402
from tools.contest import interface_check as ic  # noqa: E402
import tests.test_contest_interface_check as t  # noqa: E402
from tools.contest.runner import (  # noqa: E402
    AgentRun, AgentState, RoundState, RunnerReworkQueue, validate_blackbox_rework)
from tools.contest.roster import AgentSpec  # noqa: E402
from tools.contest.workspace import Workspace  # noqa: E402


def make_pack(checks):
    return ic.BlackBoxPack.from_dict({
        "version": 1, "pack_id": "pack", "required": True,
        "ticket_sha": "0" * 40, "base_sha": "0" * 40,
        "target_profile_sha256": "0" * 64,
        "probes": [{
            "id": "cli", "argv": ["python3", "probes/check.py"],
            "timeout_sec": 20, "needs_port": False,
            "checks": checks,
        }],
    })


def comparison(candidate_status="FAIL", row_status="FAIL", commit="abc" * 13,
               probe_status=None):
    return {
        "candidates": [{
            "name": "c1", "commit": commit, "status": candidate_status,
            "probes": [{"probe_id": "cli",
                        "status": probe_status or candidate_status}],
        }],
        "rows": [{
            "artifact_id": f"bb:pack:cli:c1:{commit}",
            "check": "behavior", "candidate": row_status,
            "mapping": "regression",
        }],
    }


def test_rework_eligible_maps_single_acceptance():
    pack = make_pack([{"id": "behavior", "expectation": "x",
                       "acceptance_ids": ["A1"]}])
    pairs = bo.rework_eligible(comparison(), pack, "c1")
    assert pairs and pairs[0][0] == "A1"


def test_rework_ambiguous_acceptance_never_blames_candidate():
    pack = make_pack([{"id": "behavior", "expectation": "x",
                       "acceptance_ids": ["A1", "A2"]}])
    assert bo.rework_eligible(comparison(), pack, "c1") == []


def test_rework_never_triggered_for_error_notrun_timeout():
    pack = make_pack([{"id": "behavior", "expectation": "x",
                       "acceptance_ids": ["A1"]}])
    # Candidate-level ERROR / NOT RUN.
    assert bo.rework_eligible(comparison(candidate_status="ERROR",
                                         probe_status="ERROR"), pack, "c1") == []
    assert bo.rework_eligible(comparison(candidate_status="NOT RUN",
                                         probe_status="NOT RUN"), pack, "c1") == []
    # Probe-level ERROR: a crashed or timed-out cell is infrastructure, not blame.
    assert bo.rework_eligible(comparison(candidate_status="FAIL",
                                         probe_status="ERROR"), pack, "c1") == []
    # Malformed row (no candidate status) is never rework material.
    comp = comparison()
    comp["rows"][0]["candidate"] = "MISSING"
    assert bo.rework_eligible(comp, pack, "c1") == []


def test_rework_message_is_sanitized():
    # The message is derived from the public Acceptance wording, never a raw
    # probe detail: only the Acceptance ID and a bounded public summary appear.
    message = bo.rework_message("A1", "Acceptance A1 is not met by the candidate commit.")
    assert "A1" in message
    assert "probe" not in message.lower()
    assert "/tmp/secret" not in message
    assert "add(2, 3)" not in message
    # Oversized detail is bounded, never the raw artifact or a secret input.
    long_detail = "x" * 5000
    assert len(bo.rework_message("A1", long_detail)) < 400


# ---------------------------------------------------------------------------
# Runner rework queue: idempotent, digest-bound, budget-limited
# ---------------------------------------------------------------------------

def _round_state(commit="abc" * 13, agent="c1", state=AgentState.READY):
    ws = Workspace(agent=agent, path=Path("/tmp/ws"), branch="b",
                   base_sha="0" * 40, kind="clone")
    run = AgentRun(agent=AgentSpec(agent, "p", "m"), workspace=ws,
                   state=state, commit=commit if state is AgentState.READY else None)
    return RoundState(round_no=1, ticket="0001", base_sha="0" * 40,
                      started_at=0, agents=[run])


def test_rework_queue_idempotent_and_budget_limited(tmp_path):
    q = RunnerReworkQueue(tmp_path / "q.json", budget=1)
    state = _round_state()
    req = {"agent": "c1", "old_sha": "abc" * 13, "pack_digest": "dig",
           "attempt": 1}
    q.enqueue(req, state)
    q.enqueue(req, state)  # duplicate: idempotent
    assert len(q.drain(state)) == 1
    # A second attempt exceeds the budget and is refused.
    ok, reason = validate_blackbox_rework(
        {"agent": "c1", "old_sha": "abc" * 13, "pack_digest": "dig", "attempt": 2},
        state, 1, "dig")
    assert not ok and "budget" in reason


def test_rework_queue_rechecks_ready_sha_and_never_endless(tmp_path):
    q = RunnerReworkQueue(tmp_path / "q.json", budget=1)
    state = _round_state()
    req = {"agent": "c1", "old_sha": "abc" * 13, "pack_digest": "dig",
           "attempt": 1}
    q.enqueue(req, state)
    # The SHA moved (the candidate reworked already): the request is stale.
    moved = _round_state(commit="def" * 13)
    assert q.drain(moved, expected_digest="dig") == []
    ok, reason = validate_blackbox_rework(req, moved, 1, "dig")
    assert not ok and "SHA moved" in reason
    # A changed pack digest invalidates the request too.
    assert validate_blackbox_rework(req, state, 1, "other")[0] is False
    # A non-READY agent is never dispatched.
    not_ready = _round_state(state=AgentState.GAVE_UP)
    assert validate_blackbox_rework(req, not_ready, 1, "dig")[0] is False


# ---------------------------------------------------------------------------
# Pack correction: a new digest requires fresh approval and preserves evidence
# ---------------------------------------------------------------------------

def test_pack_correction_new_digest_requires_approval(tmp_path):
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    cand, sha = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
    state_path = t.make_state(target, target, base,
                              [t.agent_entry("c1", cand, sha, "clone", base)])
    acceptance = t.make_acceptance(tmp_path)
    private = tmp_path / "host-private"
    author = {"calls": 0}
    def author_call(prompt):
        author["calls"] += 1
        return json.dumps({
            "pack_id": "obs", "probes": [{
                "id": "cli", "argv": ["python3", "probes/check.py"],
                "timeout_sec": 20, "needs_port": False,
                "checks": [{"id": "behavior", "expectation": "x",
                            "acceptance_ids": ["A1"]}]}],
            "sources": {"probes/check.py": t.DEFAULT_PROBE}})
    inputs = bo.ObserverInputs(
        target=target, state_path=state_path, private_dir=private,
        acceptance_map=acceptance, ticket_path=f"epic-tasks/{t.TICKET_NAME}",
        contract=(target / "calc.py").read_text(), profile=t.PROFILE,
        author_call=author_call,
        reviewer_call=lambda p: json.dumps(
            {"verdict": "approve", "findings": [], "covered_acceptance_ids": ["A1"]}),
        isolation=bo.RuntimeIsolation(lambda p, c: (True, "")), roster=None,
        rework_budget=1)
    observer = bo.BlackBoxObserver(inputs, event_source=[])
    observer.step()
    digest_before = observer.state.pack_digest
    # A correction regenerates the pack from a changed author reply: new digest.
    observer._state.pack_digest = ""
    # The author now produces a different probe (a correction after a result).
    def author_corrected(prompt):
        return json.dumps({
            "pack_id": "obs", "probes": [{
                "id": "cli", "argv": ["python3", "probes/check.py"],
                "timeout_sec": 30, "needs_port": False,
                "checks": [{"id": "behavior", "expectation": "x",
                            "acceptance_ids": ["A1"]}]}],
            "sources": {"probes/check.py": t.DEFAULT_PROBE}})
    observer.inputs.author_call = author_corrected
    observer._draft(_round_state_from(observer))
    assert observer.state.pack_digest != digest_before
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    # The old evidence is preserved: the previous bundle still exists.
    assert Path(observer.state.pack_path).is_dir()
    # The corrected pack has no approval yet, so no run may start.
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL


def _round_state_from(observer):
    from tools.contest.runner import RoundState
    data = ic._read_json_strict(observer.inputs.state_path)
    return RoundState.from_dict(dict(data))


def test_observer_state_refuses_stale_reuse():
    state = bo.ObserverState(base_sha="a" * 40)
    state.pin(base_sha="a" * 40)
    with pytest.raises(ic.IdentityError, match="stale reuse"):
        state.pin(base_sha="b" * 40)


def test_rework_queue_refuses_wrong_round_leg_and_boolean_attempt(tmp_path):
    state = _round_state()
    queue = RunnerReworkQueue(tmp_path / "queue.json")
    request = dict(agent="c1", old_sha=state.agents[0].commit, attempt=1, pack_digest="p")
    for change in (dict(round=state.round_no + 1), dict(leg=99), dict(attempt=True)):
        with pytest.raises(ValueError):
            queue.enqueue({**request, **change}, state)
