"""FIX-338 regression guards: final relay reconciliation and rework dispatch."""
from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS = ROOT / "tests"
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from tools.contest import blackbox_observer as bo  # noqa: E402
from tools.contest import runner  # noqa: E402
import tests.test_contest_blackbox_observer_330 as fixtures  # noqa: E402
import test_contest_blackbox_auto_start as direct_tests  # noqa: E402
import test_contest_workflow as workflow_tests  # noqa: E402


def _pack_reply():
    return json.dumps({
        "probes": [{
            "id": "cli",
            "argv": ["python3", "probes/check.py"],
            "timeout_sec": 20,
            "needs_port": False,
            "checks": [{"id": "behavior", "expectation": "add(2, 3) == 5",
                        "acceptance_ids": ["A1"]}],
        }],
        "sources": {"probes/check.py": fixtures.t.DEFAULT_PROBE},
    })


def _review_reply():
    return json.dumps({"verdict": "approve", "findings": [],
                       "covered_acceptance_ids": ["A1"]})


def _relay_states(tmp_path, state_path):
    data = json.loads(Path(state_path).read_text())
    agents = data["agents"]
    leg1 = json.loads(json.dumps(data))
    leg1["leg"] = 1
    leg1["agents"][1]["state"] = "WAITING"
    leg1["agents"][1]["commit"] = None
    path1 = tmp_path / "leg1"
    path1.mkdir()
    (path1 / "state.json").write_text(json.dumps(leg1))
    leg2 = json.loads(json.dumps(data))
    leg2["leg"] = 2
    path2 = tmp_path / "leg2"
    path2.mkdir()
    (path2 / "state.json").write_text(json.dumps(leg2))
    return path1 / "state.json", path2 / "state.json", leg2


def _callback_observer(tmp_path, authors, reviewers):
    observer, target, base, state_path, acceptance, private, _log = fixtures._auto_inputs(
        tmp_path,
        author=lambda prompt: authors.append(prompt) or _pack_reply(),
        reviewer=lambda prompt: reviewers.append(prompt) or _review_reply())
    observer.inputs.backend = None
    observer.inputs.kilo_backend = None
    observer.inputs.backend_factory = None
    return observer, target, base, state_path, acceptance, private


def test_final_relay_leg_reconciles_without_repeating_author_work(tmp_path):
    authors, reviewers = [], []
    observer, target, base, original, acceptance, private = _callback_observer(
        tmp_path, authors, reviewers)
    leg1, leg2, final_data = _relay_states(tmp_path, original)
    # Point the journaled observer at leg 1 and author once.
    first = bo.BlackBoxObserver(
        dataclasses.replace(observer.inputs, state_path=leg1), event_source=[]).step()
    assert first.stage == bo.STAGE_AWAITING_APPROVAL
    first_packs = {k: v["digest"] for k, v in first.packs.items()}
    author_calls = len(authors)
    assert author_calls == 2
    # A new invocation (final leg) resumes the same journal.
    resumed = bo.BlackBoxObserver(
        dataclasses.replace(observer.inputs, state_path=leg2),
        event_source=[])
    second = resumed.step()
    assert second.stage == bo.STAGE_AWAITING_APPROVAL
    assert second.leg == 2
    assert {k: v["digest"] for k, v in second.packs.items()} == first_packs
    assert len(authors) == author_calls  # no repeated author work
    # Every pending report names both candidates with their exact commits.
    expected = {run["agent"]["name"]: run["commit"]
                for run in final_data["agents"]}
    for digest in first_packs.values():
        report = json.loads(
            (private / "results" / digest / "review-report.json").read_text())
        got = {c["name"]: c.get("commit") or c.get("sha")
               for c in report["candidates"]}
        assert got == expected


def test_non_reconcilable_or_blocked_journal_is_preserved_byte_for_byte(tmp_path):
    authors, reviewers = [], []
    observer, target, base, original, acceptance, private = _callback_observer(
        tmp_path, authors, reviewers)
    leg1, leg2, final_data = _relay_states(tmp_path, original)
    observer = bo.BlackBoxObserver(
        dataclasses.replace(observer.inputs, state_path=leg1), event_source=[])
    observer.step()
    journal = private / bo.OBSERVER_STATE_FILE
    before = journal.read_bytes()
    # A mismatched round must not mutate a single byte of the journal.
    bad = json.loads(Path(leg2).read_text())
    bad["round_no"] = 99
    bad_path = tmp_path / "bad" / "state.json"
    bad_path.parent.mkdir()
    bad_path.write_text(json.dumps(bad))
    refused = bo.BlackBoxObserver(
        dataclasses.replace(observer.inputs, state_path=bad_path),
        event_source=[])
    state = refused.step()
    assert journal.read_bytes() == before
    assert state.stage == bo.STAGE_AWAITING_APPROVAL
    # Pending model work and review holds are blocked journals: preserved too.
    for mutate in ("pending", "hold"):
        observer2 = bo.BlackBoxObserver(observer.inputs, event_source=[])
        if mutate == "pending":
            observer2.state.pending_model = "author"
            observer2.state.pending_status = "in_flight"
        else:
            observer2.state.stage = bo.STAGE_PACK_REVIEW_REQUIRED
        observer2._save()
        blocked_before = journal.read_bytes()
        resumed = bo.BlackBoxObserver(
            dataclasses.replace(observer.inputs, state_path=leg2),
            event_source=[])
        resumed.step()
        assert journal.read_bytes() == blocked_before


def test_rework_attempts_are_counted_per_agent_and_budget_is_forwarded(tmp_path):
    journal = {
        "k1": {"status": "DONE", "agent": "c1"},
        "k2": {"status": "CLAIMED", "agent": "c1"},
        "k3": {"status": "DONE", "agent": "c2"},
        "k4": {"status": "FAILED", "agent": "c2"},
        "k5": {"status": "DONE", "agent": "c3"},
    }
    assert runner.rework_attempts_for(journal, "c1") == 2
    assert runner.rework_attempts_for(journal, "c2") == 2
    assert runner.rework_attempts_for(journal, "c3") == 1
    # Queue budget 0 refuses every attempt; budget 2 allows the second one.
    from tools.contest.runner import AgentRun, AgentState, RoundState
    from tools.contest.roster import AgentSpec
    from tools.contest.workspace import Workspace
    ws = Workspace(agent="c1", path=Path("/tmp/ws"), branch="b",
                   base_sha="0" * 40, kind="clone")
    state = RoundState(round_no=1, ticket="0001", base_sha="0" * 40,
                       started_at=0,
                       agents=[AgentRun(agent=AgentSpec("c1", "p", "m"),
                                        workspace=ws, state=AgentState.READY,
                                        commit="a" * 40)])
    request = {"round": 1, "leg": None, "agent": "c1", "old_sha": "a" * 40,
               "pack_digest": "d", "attempt": 2, "acceptance_id": "A1"}
    q0 = runner.RunnerReworkQueue(tmp_path / "q0.json", budget=0)
    with pytest.raises(ValueError):
        q0.enqueue(request, state)
    q2 = runner.RunnerReworkQueue(tmp_path / "q2.json", budget=2)
    q2.enqueue(request, state)
    assert len(q2.drain(state)) == 1


def _minimal_roster(tmp_path, name, extra=""):
    from tools.contest.roster import load_roster
    directory = tmp_path / name
    directory.mkdir()
    text = """
[contest]
gate_llm_profile = gate
blackbox_observer_enabled = true
""" + extra + """

[gate]
base_url = https://example/v1
api_key = test-key
model = test/model

[contest.agent.alpha]
model = kenary/hy3:free
"""
    path = directory / "contest.ini"
    path.write_text(text, encoding="utf-8")
    return load_roster(path)


def test_rework_budget_config_default_zero_two_and_malformed(tmp_path):
    from tools.contest import blackbox_observer as bo
    from types import SimpleNamespace
    assert _minimal_roster(tmp_path, "default").blackbox_rework_budget == 1
    assert _minimal_roster(
        tmp_path, "zero", "blackbox_rework_budget = 0\n").blackbox_rework_budget == 0
    assert _minimal_roster(
        tmp_path, "two", "blackbox_rework_budget = 2\n").blackbox_rework_budget == 2
    assert _minimal_roster(
        tmp_path, "bad", "blackbox_rework_budget = many\n").blackbox_rework_budget == 1
    assert _minimal_roster(
        tmp_path, "negative", "blackbox_rework_budget = -1\n").blackbox_rework_budget == 1
    roster = SimpleNamespace(blackbox_rework_budget=0)
    assert bo._effective_rework_budget(SimpleNamespace(rework_budget=None), roster) == 0
    assert bo._effective_rework_budget(SimpleNamespace(rework_budget=2), roster) == 2
    assert bo._effective_rework_budget(SimpleNamespace(rework_budget=None), None) == 1
    state = bo.ObserverState(round_no=1, stage=bo.STAGE_RUNNING, target="/x",
                             state_path="/x/state.json", base_sha="a" * 40)
    data = state.to_dict()
    data.pop("rework_budget")
    assert bo.ObserverState.from_dict(data).rework_budget == 1
    data["rework_budget"] = 0
    assert bo.ObserverState.from_dict(data).rework_budget == 0


def _ready_state(commit="a" * 40, agent="c1"):
    from tools.contest.runner import AgentRun, AgentState, RoundState
    from tools.contest.roster import AgentSpec
    from tools.contest.workspace import Workspace
    ws = Workspace(agent=agent, path=Path("/tmp/ws"), branch="b",
                   base_sha="0" * 40, kind="clone")
    return RoundState(round_no=1, ticket="0001", base_sha="0" * 40, started_at=0,
                      agents=[AgentRun(agent=AgentSpec(agent, "p", "m"),
                                       workspace=ws, state=AgentState.READY,
                                       commit=commit)])


def test_zero_budget_refuses_targeted_rework_and_attempts_are_per_agent(monkeypatch):
    from tools.contest import interface_check as ic
    commit = "a" * 40
    state = _ready_state(commit)
    request = {"round": 1, "leg": None, "agent": "c1", "old_sha": commit,
               "pack_digest": "d", "attempt": 1, "acceptance_id": "A1",
               "message": "public Acceptance summary"}
    monkeypatch.setattr(ic, "eligible_candidates",
                        lambda state, target: ([{"name": "c1", "commit": commit}], []))
    with pytest.raises(ValueError, match="budget 0"):
        runner._targeted_rework(state, request, "d", Path("/tmp"), budget=0)
    runs = runner._targeted_rework(
        state, dict(request, attempt=2), "d", Path("/tmp"), budget=2)
    assert runs[0].leg_note.endswith("public Acceptance summary")
    journal = {
        "k1": {"status": "DONE", "agent": "c1"},
        "k2": {"status": "CLAIMED", "agent": "c1"},
        "k3": {"status": "DONE", "agent": "c2"},
    }
    assert runner.rework_attempts_for(journal, "c1") == 2
    assert runner.rework_attempts_for(journal, "c2") == 1


def test_shared_dispatch_journal_refuses_claimed_rework_for_both_owners(
        tmp_path, capsys):
    from types import SimpleNamespace
    from tools.contest import blackbox_observer as bo, cli, interface_check as ic
    from tools.contest import runner, workflow as wf
    private = tmp_path / "private"
    private.mkdir()
    commit = "a" * 40
    state = _ready_state(commit)
    request = {"round": 1, "leg": None, "agent": "c1", "old_sha": commit,
               "pack_digest": "d", "attempt": 1, "acceptance_id": "A1",
               "message": "PRIVATE PROBE SOURCE MUST NOT BE FORWARDED"}
    ic._write_json_atomic(
        private / bo.OBSERVER_STATE_FILE,
        bo.ObserverState(round_no=1, stage=bo.STAGE_RUNNING, rework_budget=2,
                         base_sha="0" * 40).to_dict())
    ic._write_json_atomic(private / "rework.json",
                          {"version": 1, "requests": [request]})
    key = wf.sha256_text(ic.canonical_json(runner._rework_key(request)))
    ic._write_json_atomic(
        private / "rework-dispatch.json",
        {"budget": 2, "requests": {key: {
            "status": "CLAIMED", "agent": "c1", "old_sha": commit,
            "pack_digest": "d", "attempt": 1}}})
    args = SimpleNamespace(ticket="1")
    dispatched, returned = cli._direct_rework_pending(
        args, config=None, env={}, workspaces=[], state=state,
        leg_out=tmp_path, private=private, ticket_path=tmp_path / "t.md",
        round_profile=None, observer_wake=None)
    assert dispatched is False and returned is state
    assert "reconciliation" in capsys.readouterr().err
    workflow_state = SimpleNamespace(
        stages={"rework_budget": 2}, model_review={"acceptance_map": []},
        contest={"output": str(tmp_path)})
    with pytest.raises(wf.WorkflowError, match="interrupted targeted rework"):
        wf._rework_pending(None, workflow_state, state, private)


def test_duplicate_rework_signal_keeps_running_for_budget_two(tmp_path, monkeypatch):
    """A duplicate notification for a SHA already queued must not enqueue a
    second attempt, hold for review, or publish COMPLETE before the new SHA."""
    from types import SimpleNamespace
    observer = bo.BlackBoxObserver(bo.ObserverInputs(
        target=tmp_path, state_path=tmp_path / "state.json",
        private_dir=tmp_path / "private", acceptance_map=tmp_path / "acceptance.json",
        ticket_path=""), event_source=[])
    observer._state = bo.ObserverState(
        round_no=1, stage=bo.STAGE_RUNNING, rework_budget=2, base_sha="a" * 40,
        pack_digest="d", pack_path="", packs={"k": {"digest": "d", "path": str(tmp_path)}},
        attempts={"c1": {"count": 1, "sha": "abc"}})
    observer._save = lambda: None
    observer._approved_packs = lambda: [
        ("k", {"digest": "d", "path": ""}, tmp_path, "d")]
    observer._ready_candidates = lambda round_state: (
        [{"name": "c1", "commit": "abc"}], [])
    observer._results_dir = lambda: tmp_path
    observer._find_rework = lambda *args, **kwargs: None
    monkeypatch.setattr(bo.ic, "run_blackbox", lambda *args, **kwargs: {
        "status": "RUN", "comparison": {
            "candidates": [{"name": "c1", "commit": "abc", "status": "FAIL"}],
            "rows": []}})
    state = observer._run_auto(SimpleNamespace(agents=[
        SimpleNamespace(terminal=True)]))
    assert state.stage == bo.STAGE_RUNNING


def test_direct_two_leg_relay_reconciles_final_leg_and_candidates(
        tmp_path, monkeypatch, capsys):
    """The real fake-Kilo CLI must pin final-leg candidates in pending reports."""
    def hook(scenario, probe):
        def turn_b(directory, text):
            if probe.observer_reply(directory, text):
                return
            if "leg 2 of a relay" in text:
                direct_tests.work_ready(directory, text)
            else:
                direct_tests.work_no_test(directory, text)
        scenario["turns_by_name"]["01-agent-b"] = {
            "on_prompt": turn_b, "events": ["busy", "idle"]}

    code, _fake, _probe, _target, _base, out, private = direct_tests._run(
        tmp_path, monkeypatch, extra=("--legs", "2"), agent_b_ready=False,
        scenario_hook=hook, hold_timeout=20.0)
    assert code == 0, capsys.readouterr().err
    assert not (out / "state.json").exists()
    final = json.loads((out.parent / (out.name + ".2") / "state.json").read_text())
    assert {run["agent"]["name"]: run["state"] for run in final["agents"]} == {
        "agent-a": "READY", "agent-b": "READY"}
    state = bo._read_state(private)
    assert state and state.leg == 2, capsys.readouterr().err
    assert state.stage == bo.STAGE_AWAITING_APPROVAL
    expected = {run["agent"]["name"]: run["commit"] for run in final["agents"]}
    for entry in state.packs.values():
        report = json.loads(
            (private / "results" / entry["digest"] / "review-report.json").read_text())
        assert {candidate["name"]: candidate.get("commit") or candidate.get("sha")
                for candidate in report["candidates"]} == expected


def test_rework_dispatch_validates_approval_identity_and_claim(tmp_path):
    """Approved requests are bound to one pinned SHA and cannot leak source."""
    from tools.contest import interface_check as ic
    from tools.contest import runner as runner_mod
    authors, reviewers = [], []
    observer, target, _base, state_path, _acceptance, private, _log = (
        fixtures._auto_inputs(
            tmp_path,
            author=lambda prompt: authors.append(prompt) or fixtures._author_reply(prompt),
            reviewer=lambda prompt: reviewers.append(prompt) or fixtures._reviewer_reply(prompt)))
    observer.inputs.backend = None
    observer.inputs.kilo_backend = None
    observer.inputs.backend_factory = None
    first = observer.step()
    assert first.stage == bo.STAGE_AWAITING_APPROVAL
    fixtures._approve(observer, target, _base, _acceptance)
    for entry in observer.state.packs.values():
        approval = ic.read_approval(Path(entry["path"]) / ic.APPROVAL_FILE)
        entry["approval_digest"] = approval.pinned_digest()
    observer.state.stage = bo.STAGE_RUNNING
    observer._save()
    current = runner_mod.RoundState.from_dict(json.loads(Path(state_path).read_text()))
    by_name = {run.agent.name: run.commit for run in current.agents}
    digest = next(iter(observer.state.packs.values()))["digest"]
    request = {"round": current.round_no, "leg": current.leg, "agent": "c1",
               "old_sha": by_name["c1"], "pack_digest": digest, "attempt": 1,
               "acceptance_id": "A1", "message": "PRIVATE PROBE SOURCE"}
    ok, reason, safe, pinned = runner_mod.validate_rework_dispatch(
        private, current, observer.state, request, budget=1)
    assert ok, reason
    assert pinned and safe["agent"] == "c1"
    for mismatch in ({"leg": 2}, {"base_sha": "f" * 40},
                     {"acceptance_map_sha256": "f" * 64}):
        stale = dataclasses.replace(observer.state, **mismatch)
        assert not runner_mod.validate_rework_dispatch(
            private, current, stale, request, budget=1)[0], mismatch
    # The first matching pack must not hide a withdrawn peer approval.
    stale = dataclasses.replace(observer.state, packs={
        k: dict(v) for k, v in observer.state.packs.items()})
    list(stale.packs.values())[-1]["approval_digest"] = ""
    assert not runner_mod.validate_rework_dispatch(
        private, current, stale, request, budget=1)[0]
    assert "message" not in safe and "PRIVATE PROBE SOURCE" not in json.dumps(safe)
    assert not runner_mod.validate_rework_dispatch(
        private, current, observer.state, dict(request, acceptance_id=""), budget=1)[0]
    assert not runner_mod.validate_rework_dispatch(
        private, current, observer.state, dict(request, old_sha="0" * 40), budget=1)[0]
    assert not runner_mod.validate_rework_dispatch(
        private, current, observer.state, dict(request, round=99), budget=1)[0]
    assert not runner_mod.validate_rework_dispatch(
        private, current, observer.state, dict(request, pack_digest="f" * 64), budget=1)[0]


def test_workflow_dispatches_each_approved_rework_attempt_for_a_new_sha(
        tmp_path, monkeypatch):
    """A budget-two workflow rechecks each validated rework exactly once."""
    from types import SimpleNamespace
    from tools.contest import workflow as wf

    repo, base = workflow_tests.make_target(tmp_path)
    out = repo / "contest-out" / "1"
    out.mkdir(parents=True)
    ready = SimpleNamespace(agents=[SimpleNamespace(
        agent=SimpleNamespace(name="one"), state=SimpleNamespace(value="READY"),
        commit="a" * 40, resumable=False)])
    driver = workflow_tests.WorkflowDriver(target=repo)
    monkeypatch.setattr(driver, "_save", lambda state: None)
    monkeypatch.setattr(driver, "_mechanical", lambda state: wf.EXIT_OK)
    state = wf.WorkflowState(
        workflow_id="w", target=str(repo), ticket_number=1,
        ticket_commit_sha=base, ticket_path="epic-tasks/01-test.md",
        model_review={"public_behavior": "required",
                      "acceptance_map": [{"id": "A1", "text": "add returns 2"}]},
        contest={"output": str(out)})
    stages = iter([
        {"stage": "REWORKING"}, {"stage": "RUNNING"},
        {"stage": "REWORKING"}, {"stage": "RUNNING"},
        {"stage": "COMPLETE", "blackbox_status": []},
    ])
    observe_calls, dispatch_calls = [], []

    def observe(_driver, state_, _out, _current):
        observe_calls.append(state_.observer.get("stage"))
        return next(stages)

    def dispatch(_driver, state_, _current, _private):
        journal = state_.stages.setdefault("rework", {})
        dispatch_calls.append(journal.copy())
        journal[f"k{len(dispatch_calls)}"] = {"status": "DONE", "agent": "one"}
        return len(dispatch_calls) <= 2

    monkeypatch.setattr(wf, "_observe_once", observe)
    monkeypatch.setattr(wf, "_rework_pending", dispatch)
    monkeypatch.setattr(wf, "_checked_round", lambda *args: ready)
    monkeypatch.setattr(wf, "_private_dir", lambda *args: tmp_path / "private")
    monkeypatch.setattr(wf, "_resolve_roster",
                        lambda *args: SimpleNamespace(blackbox_observer_enabled=True))
    assert wf._after_dispatch(driver, state) == wf.EXIT_OK
    assert len(dispatch_calls) == 2
    assert len(observe_calls) == 5
    assert state.observer["stage"] == "COMPLETE"

    # A refused reconciliation can leave the journal unchanged. Yield to
    # the operator after the enqueue step instead of looping indefinitely.
    stages = iter([{"stage": "REWORKING"}, {"stage": "REWORKING"}])
    assert wf._after_dispatch(driver, state) == wf.EXIT_HOLD
    assert len(observe_calls) == 7
    assert len(dispatch_calls) == 2


def test_direct_claim_excludes_concurrent_workflow_dispatch(tmp_path, monkeypatch):
    """Stop the first owner after reading the queue, before durable CLAIMED."""
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from types import SimpleNamespace
    from tools.contest import cli, workflow as wf, interface_check as ic

    current = _ready_state()
    private = tmp_path / "revision"
    private.mkdir(mode=0o700)
    ic._write_json_atomic(private / bo.OBSERVER_STATE_FILE, bo.ObserverState(
        round_no=1, stage=bo.STAGE_RUNNING, rework_budget=1,
        base_sha=current.base_sha).to_dict())
    request = dict(agent="c1", old_sha=current.agents[0].commit,
                   pack_digest="d", attempt=1, acceptance_id="A1")
    runner.RunnerReworkQueue(private / "rework.json").enqueue(request, current)
    entered, release = threading.Event(), threading.Event()
    calls = []

    def pause(*args, **kwargs):
        calls.append(True)
        entered.set()
        assert release.wait(5)
        return False, "fixture refusal", {}, ""

    monkeypatch.setattr(runner, "validate_rework_dispatch", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            cli._direct_rework_pending, SimpleNamespace(ticket="1"), config=None,
            env={}, workspaces=[], state=current, leg_out=tmp_path, private=private,
            ticket_path=tmp_path / "ticket.md", round_profile=None, observer_wake=None)
        try:
            assert entered.wait(5)
            with pytest.raises(wf.WorkflowError, match="dispatch busy"):
                wf._rework_pending(None, SimpleNamespace(stages={}), current, private)
        finally:
            release.set()
        assert future.result() == (False, current)
    assert len(calls) == 1


def test_direct_observer_exception_cannot_authorize_old_rework(tmp_path, monkeypatch):
    """A completed thread alone does not establish a successful observation."""
    from tools.contest import cli

    def fail(*args, **kwargs):
        raise RuntimeError("fixture failure")

    monkeypatch.setattr(cli, "_direct_observer_step", fail)
    wake, finish = cli._direct_observer_worker(
        None, repo=tmp_path, out_dir=tmp_path, private=tmp_path,
        acceptance=None, contract=None, ticket_rel=None, roster_path=None,
        host_config=None, launch=None)
    assert not finish()
    wake(_ready_state())
    assert finish() is False
