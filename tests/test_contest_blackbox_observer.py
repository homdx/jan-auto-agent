"""tests/test_contest_blackbox_observer.py — WORKFLOW-2A blinded observer core.

Builds a real target repository and a fake contest that emits READY events while
other candidates remain active, then drives the observer with injected fake
model calls and a probe runner.  The tests cover: the log-line wakeup parser never
deriving a SHA or READY status from text, drafting starting exactly once at the
first READY, the author receiving only approved inputs (never candidate data),
no probe before a matching human approval, a candidate READY during review being
queued and run once against its recorded SHA, resume running only missing work,
and a terminal round without a READY ending without a model call.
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


def _sandbox_supported():
    try:
        from tools.contest.isolation import SandboxIsolationPolicy
        return SandboxIsolationPolicy.discover().runtime_supported()
    except Exception:  # noqa: BLE001
        return False


requires_sandbox = pytest.mark.skipif(
    not _sandbox_supported(), reason="requires a working bubblewrap runtime")


def _prove_isolated(private_dir, candidate_paths):
    return True, ""


def _author_reply(prompt):
    return json.dumps({
        "pack_id": "obs",
        "probes": [{
            "id": "cli",
            "argv": ["python3", "probes/check.py"],
            "timeout_sec": 20,
            "needs_port": False,
            "checks": [{"id": "behavior", "expectation": "add(2, 3) == 5",
                        "acceptance_ids": ["A1"]}],
        }],
        "sources": {"probes/check.py": t.DEFAULT_PROBE},
    })


def _reviewer_reply(prompt):
    return json.dumps({"verdict": "approve", "findings": [],
                       "covered_acceptance_ids": ["A1"]})


def make_observer(tmp_path, *, event_source=None, candidates=None, monkeypatch=None,
                  author_call=None, reviewer_call=None, prove=_prove_isolated,
                  run_blackbox=None, state=None, active_extra=False):
    """A fully wired observer against a real target with injected fakes."""
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    if candidates is None:
        cand_path, cand_sha = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
        candidates = [("c1", cand_path, cand_sha)]
    agents = [t.agent_entry(name, path, sha, "clone", base)
              for name, path, sha in candidates]
    if active_extra:
        active = tmp_path / "active"
        active.mkdir()
        agents.append(t.agent_entry("c2", active, None, "clone", base, state="PROMPTED"))
    state_path = t.make_state(target, target, base, agents)
    acceptance = t.make_acceptance(tmp_path)
    private_dir = tmp_path / "host-private"
    inputs = bo.ObserverInputs(
        target=target, state_path=state_path, private_dir=private_dir,
        acceptance_map=acceptance, ticket_path=f"epic-tasks/{t.TICKET_NAME}",
        contract=(target / "calc.py").read_text(), profile=t.PROFILE,
        author_call=author_call or _author_reply,
        reviewer_call=reviewer_call or _reviewer_reply,
        isolation=bo.RuntimeIsolation(prove), roster=None, rework_budget=1)
    observer = bo.BlackBoxObserver(inputs, event_source=event_source)
    if run_blackbox is not None and monkeypatch is not None:
        monkeypatch.setattr(ic, "run_blackbox", run_blackbox)
    return observer, target, base, state_path, acceptance, private_dir


def approve_observed(observer, target, base, acceptance, approver="human|http://human|h"):
    bundle = Path(observer.state.pack_path)
    author = ic.Identity("author", "http://author", "a")
    reviewer = ic.Identity("reviewer", "http://review", "r")
    pins = {
        "round_no": 1, "target": str(target.resolve()),
        "git_common_dir": t.git(target, "rev-parse", "--path-format=absolute",
                                "--git-common-dir"),
        "ticket_path": f"epic-tasks/{t.TICKET_NAME}",
        "ticket_blob_sha256": t.ticket_blob(target, base),
        "acceptance_map_sha256": ic.load_acceptance_map(acceptance)[1],
        "base_sha": base, "target_profile_sha256": t.profile_sha(target, base),
    }
    return ic.approve_pack(bundle, ic.parse_identity(approver, name="approver"),
                           author=author, reviewer=reviewer,
                           entrants=[ic.Identity("p", "", "m")], pins=pins)


# ---------------------------------------------------------------------------
# Log wakeup parser
# ---------------------------------------------------------------------------

def test_parse_contest_event_wakeup_and_never_sha():
    # A READY line wakes the observer.
    event = bo.parse_contest_event("agent c1 state READY")
    assert event is not None and event["kind"] == "wakeup"
    # An unrelated line does not.
    assert bo.parse_contest_event("compaction exhausted, retrying") is None
    assert bo.parse_contest_event("") is None
    assert bo.parse_contest_event(None) is None
    # The parser must never fabricate a SHA or READY status from log text.
    payload = json.dumps(bo.parse_contest_event("c1 READY 4f05c1ab"))
    assert "4f05c1ab" not in payload
    assert "line" not in payload
    assert "READY" not in payload
    # Truncation is safe: a partial line never fabricates a wakeup or a SHA.
    assert bo.parse_contest_event("c1 READ") is None


# ---------------------------------------------------------------------------
# Drafting
# ---------------------------------------------------------------------------

def test_observer_drafts_once_on_first_ready(tmp_path, monkeypatch):
    calls = {"author": 0}
    author = lambda prompt: (calls.__setitem__("author", calls["author"] + 1)
                             or _author_reply(prompt))
    run = lambda *a, **k: {"status": "RUN", "comparison": {"candidates": []},
                           "reason": ""}
    observer, *_ = make_observer(tmp_path, monkeypatch=monkeypatch, author_call=author,
                                 run_blackbox=run)
    # First tick: WAITING -> DRAFTING -> REVIEWING -> AWAITING_APPROVAL.
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    assert calls["author"] == 1
    # Duplicate events never re-author.
    observer.step()
    assert calls["author"] == 1
    assert observer.state.pack_digest


def test_author_receives_only_approved_inputs(tmp_path, monkeypatch):
    """Seed candidate-only canaries and prove none reach the authoring input."""
    seen = {"prompt": None}
    def author(prompt):
        seen["prompt"] = prompt
        return _author_reply(prompt)
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    cand, sha = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
    # Candidate-only canaries in the worktree and in a candidate-only log/result.
    (cand / "canary.txt").write_text("CANDIDATE_ONLY_SECRET")
    (cand / "result-canary.json").write_text("CANDIDATE_RESULT_SECRET")
    state_path = t.make_state(target, target, base,
                              [t.agent_entry("c1", cand, sha, "clone", base)])
    acceptance = t.make_acceptance(tmp_path)
    private_dir = tmp_path / "host-private"
    inputs = bo.ObserverInputs(
        target=target, state_path=state_path, private_dir=private_dir,
        acceptance_map=acceptance, ticket_path=f"epic-tasks/{t.TICKET_NAME}",
        contract=(target / "calc.py").read_text(), profile=t.PROFILE,
        author_call=author, reviewer_call=_reviewer_reply,
        isolation=bo.RuntimeIsolation(_prove_isolated), roster=None,
        rework_budget=1)
    observer = bo.BlackBoxObserver(inputs, event_source=[])
    observer.step()
    prompt = seen["prompt"] or ""
    assert "CANDIDATE_ONLY_SECRET" not in prompt
    assert "CANDIDATE_RESULT_SECRET" not in prompt
    assert "## Ticket" in prompt
    assert "## Acceptance IDs" in prompt
    assert "## Base public contract" in prompt
    assert "## Pinned profile" in prompt
    # The pack files never carry the canaries either.
    bundle = Path(observer.state.pack_path)
    for pack_file in bundle.rglob("*"):
        if pack_file.is_file():
            assert "CANDIDATE_ONLY_SECRET" not in pack_file.read_text(
                encoding="utf-8", errors="ignore")
            assert "CANDIDATE_RESULT_SECRET" not in pack_file.read_text(
                encoding="utf-8", errors="ignore")


# ---------------------------------------------------------------------------
# Approval and execution
# ---------------------------------------------------------------------------

def test_no_probe_before_approval(tmp_path, monkeypatch):
    ran = {"count": 0}
    def run(*a, **k):
        ran["count"] += 1
        return {"status": "RUN", "comparison": {"candidates": []}}
    observer, target, base, _state_path, acceptance, _ = make_observer(
        tmp_path, monkeypatch=monkeypatch, run_blackbox=run)
    observer.step()  # draft -> review -> await approval
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    assert ran["count"] == 0
    # A missing approval never runs a probe.
    observer.step()
    assert ran["count"] == 0
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    # Matching human approval lets exactly one run happen.
    approve_observed(observer, target, base, acceptance)
    observer.step()
    assert ran["count"] == 1
    assert observer.state.stage in (bo.STAGE_RUNNING, bo.STAGE_COMPLETE)


def test_candidate_ready_during_review_queued_and_runs_once(tmp_path, monkeypatch):
    """A candidate READY during review is queued and runs once after approval."""
    ran = {"count": 0, "shas": []}
    def run(state, pack, *, target=None, output=None, roster=None, **kwargs):
        ran["count"] += 1
        eligible, _ = ic.eligible_candidates(state, target)
        for e in eligible:
            ran["shas"].append(e["commit"])
        return {"status": "RUN", "comparison": {
            "candidates": [{"name": e["name"], "commit": e["commit"], "status": "PASS",
                            "probes": []} for e in eligible]}}
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    c1, sha1 = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
    state_path = t.make_state(target, target, base,
                              [t.agent_entry("c1", c1, sha1, "clone", base)])
    acceptance = t.make_acceptance(tmp_path)
    private_dir = tmp_path / "host-private"
    inputs = bo.ObserverInputs(
        target=target, state_path=state_path, private_dir=private_dir,
        acceptance_map=acceptance, ticket_path=f"epic-tasks/{t.TICKET_NAME}",
        contract=(target / "calc.py").read_text(), profile=t.PROFILE,
        author_call=_author_reply, reviewer_call=_reviewer_reply,
        isolation=bo.RuntimeIsolation(_prove_isolated), roster=None,
        rework_budget=1)
    observer = bo.BlackBoxObserver(inputs, event_source=[])
    monkeypatch.setattr(ic, "run_blackbox", run)
    observer.step()  # draft -> await approval
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    # During review a second candidate becomes READY.
    c2, sha2 = t.clone_candidate(tmp_path, target, "c2", t.FIXED)
    second = t.agent_entry("c2", c2, sha2, "clone", base)
    state2 = json.loads(state_path.read_text())
    state2["agents"].append(second)
    state_path.write_text(json.dumps(state2))
    # Approve, then run: both candidates run once each against their SHAs.
    approve_observed(observer, target, base, acceptance)
    observer.step()
    assert set(ran["shas"]) == {sha1, sha2}
    assert ran["count"] == 1


def test_terminal_round_without_ready_ends_without_model_call(tmp_path, monkeypatch):
    author = lambda prompt: pytest.fail("author must not be called")
    reviewer = lambda prompt: pytest.fail("reviewer must not be called")
    observer, target, base, _state_path, acceptance, _ = make_observer(
        tmp_path, monkeypatch=monkeypatch, author_call=author, reviewer_call=reviewer)
    # No candidate: all agents are terminal non-READY.
    empty = tmp_path / "empty"
    empty.mkdir()
    target2, base2 = t.init_target(empty)
    t.tmp_target = (target2, base2)
    state_path = t.make_state(target2, target2, base2, [
        t.agent_entry("c1", target2, None, "clone", base2, state="GAVE_UP")])
    acceptance2 = t.make_acceptance(tmp_path)
    private_dir = tmp_path / "host-private2"
    inputs = bo.ObserverInputs(
        target=target2, state_path=state_path, private_dir=private_dir,
        acceptance_map=acceptance2, ticket_path=f"epic-tasks/{t.TICKET_NAME}",
        contract="", profile=t.PROFILE, author_call=author,
        reviewer_call=reviewer, isolation=bo.RuntimeIsolation(_prove_isolated),
        roster=None, rework_budget=1)
    observer = bo.BlackBoxObserver(inputs, event_source=[])
    observer.step()
    assert observer.state.stage == bo.STAGE_NOT_RUN
    assert "without a READY candidate" in observer.state.reason


# ---------------------------------------------------------------------------
# Resume and idempotency
# ---------------------------------------------------------------------------

def test_resume_runs_only_missing_work(tmp_path, monkeypatch):
    """A resume with a cached base and a completed cell runs only the new SHA."""
    ran = {"count": 0, "shas": []}
    def run(state, pack, *, target=None, output=None, roster=None, **kwargs):
        ran["count"] += 1
        eligible, _ = ic.eligible_candidates(state, target)
        for e in eligible:
            ran["shas"].append(e["commit"])
        return {"status": "RUN", "comparison": {
            "candidates": [{"name": e["name"], "commit": e["commit"], "status": "PASS",
                            "probes": []} for e in eligible]}}
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    c1, sha1 = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
    # c2 is still working when the observer first checks c1, so the observer
    # must stay RUNNING and never go terminal before the round ends.
    c2, _ = t.clone_candidate(tmp_path, target, "c2", t.FIXED)
    state_path = t.make_state(target, target, base, [
        t.agent_entry("c1", c1, sha1, "clone", base),
        t.agent_entry("c2", c2, None, "clone", base, state="PROMPTED")])
    acceptance = t.make_acceptance(tmp_path)
    private_dir = tmp_path / "host-private"
    inputs = bo.ObserverInputs(
        target=target, state_path=state_path, private_dir=private_dir,
        acceptance_map=acceptance, ticket_path=f"epic-tasks/{t.TICKET_NAME}",
        contract=(target / "calc.py").read_text(), profile=t.PROFILE,
        author_call=_author_reply, reviewer_call=_reviewer_reply,
        isolation=bo.RuntimeIsolation(_prove_isolated), roster=None,
        rework_budget=1)
    observer = bo.BlackBoxObserver(inputs, event_source=[])
    monkeypatch.setattr(ic, "run_blackbox", run)
    observer.step()
    approve_observed(observer, target, base, acceptance)
    observer.step()
    assert ran["shas"] == [sha1]
    assert observer.state.stage == bo.STAGE_RUNNING
    # Resume: c2 is READY now; the observer re-runs and picks up its SHA.
    c2_sha = t.git(c2, "rev-parse", "HEAD")
    state2 = json.loads(state_path.read_text())
    for entry in state2["agents"]:
        if entry["agent"]["name"] == "c2":
            entry["state"] = "READY"
            entry["commit"] = c2_sha
    state_path.write_text(json.dumps(state2))
    observer.step()
    assert c2_sha in ran["shas"]
    assert ran["count"] == 2


def test_duplicate_events_and_restart_are_idempotent(tmp_path, monkeypatch):
    calls = {"author": 0}
    def author(prompt):
        calls["author"] += 1
        return _author_reply(prompt)
    observer, target, base, _state_path, acceptance, private_dir = make_observer(
        tmp_path, monkeypatch=monkeypatch, author_call=author,
        event_source=["c1 READY", "c1 READY", "state READY", ""])
    observer.step()
    assert calls["author"] == 1
    # Restart from the saved state: no re-authoring, same pack digest.
    digest = observer.state.pack_digest
    resumed = bo.BlackBoxObserver(bo.ObserverInputs(
        target=target, state_path=observer.inputs.state_path,
        private_dir=private_dir, acceptance_map=acceptance,
        ticket_path=f"epic-tasks/{t.TICKET_NAME}", contract="", profile=t.PROFILE,
        author_call=author, reviewer_call=_reviewer_reply,
        isolation=bo.RuntimeIsolation(_prove_isolated), roster=None,
        rework_budget=1), event_source=[])
    resumed.step()
    assert resumed.state.pack_digest == digest
    assert calls["author"] == 1
    assert resumed.state.stage in (bo.STAGE_REVIEWING, bo.STAGE_AWAITING_APPROVAL)


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------

def test_observer_refuses_without_isolation(tmp_path, monkeypatch):
    def no_prove(private_dir, candidate_paths):
        return False, "candidate tools can read the private bundle"
    author = lambda prompt: pytest.fail("author must not be called without isolation")
    observer, *_ = make_observer(tmp_path, monkeypatch=monkeypatch,
                                 author_call=author, prove=no_prove)
    observer.step()
    assert observer.state.stage == bo.STAGE_NOT_RUN
    assert "hidden execution refused" in observer.state.reason


# ---------------------------------------------------------------------------
# Standalone CLI
# ---------------------------------------------------------------------------

def test_observer_standalone_cli_status_and_redaction(tmp_path, capsys):
    """`observe status` is a standalone CLI that reveals only stage and digest."""
    from tools.contest import cli
    private = tmp_path / "host-private"
    bo._write_state(private, bo.ObserverState(
        round_no=3, stage=bo.STAGE_RUNNING, pack_digest="a" * 64,
        pack_path="/secret/bundle"))
    rc = cli.main(["observe", "status", "--state",
                   str(private / bo.OBSERVER_STATE_FILE), "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    import json as _json
    status = _json.loads(out)
    assert status["stage"] == bo.STAGE_RUNNING
    assert status["pack_digest"] == "a" * 64
    assert "pack_path" not in status
    assert "/secret/bundle" not in out
    # A state dir with no observer state is a named refusal, never a traceback.
    empty = tmp_path / "empty"
    rc = cli.main(["observe", "status", "--state", str(empty)])
    assert rc == 1


def test_observer_cli_matches_operator_command_contract(capsys):
    """The documented root actions and state/digest/actor flags stay stable."""
    from tools.contest import cli

    def help_text(argv):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 0
        captured = capsys.readouterr()
        return captured.out + captured.err

    root = help_text(["observe", "--help"])
    assert all(action in root for action in ("start", "resume", "status", "approve"))
    status = help_text(["observe", "status", "--help"])
    assert "--state" in status and "--json" in status
    approve = help_text(["observe", "approve", "--help"])
    assert all(flag in approve for flag in ("--state", "--digest", "--actor"))


def test_blinded_before_approval_and_rechecks_isolation_on_resume(tmp_path, monkeypatch):
    observer, target, base, state, acceptance, private = make_observer(tmp_path)
    monkeypatch.setattr(ic, "eligible_candidates", lambda *a: pytest.fail("read workspace"))
    assert observer.step().stage == bo.STAGE_AWAITING_APPROVAL
    review = ic.read_review(Path(observer.state.pack_path) / ic.REVIEW_FILE)
    assert review.acceptance_map_sha256 == ic.load_acceptance_map(acceptance)[1]
    approve_observed(observer, target, base, acceptance)
    observer.inputs.isolation = None
    # The observer now auto-discovers the real runtime policy.  Simulate a
    # missing/failed host proof explicitly instead of relying on None to mean it.
    monkeypatch.setattr(bo, "check_isolation",
                        lambda *args, **kwargs: (False, "runtime proof unavailable"))
    assert bo.BlackBoxObserver(observer.inputs).step().stage == bo.STAGE_NOT_RUN


def test_private_storage_and_bad_round_pins_stop_before_authoring(tmp_path):
    observer, target, base, state, acceptance, private = make_observer(
        tmp_path, author_call=lambda _: pytest.fail("model called"))
    observer.inputs.private_dir = target / "private"
    assert bo.BlackBoxObserver(observer.inputs).step().stage == bo.STAGE_NOT_RUN
    assert not (target / "private").exists()
    observer.inputs.private_dir = private
    data = json.loads(state.read_bytes())
    data["profile_sha256"] = "0" * 64
    state.write_text(json.dumps(data))
    assert observer.step().stage == bo.STAGE_NOT_RUN


def test_model_failure_stops_and_restart_does_not_repeat_draft(tmp_path):
    calls = []

    def unavailable(prompt):
        calls.append(1)
        raise ValueError("provider unavailable")

    observer, *_ = make_observer(tmp_path, author_call=unavailable)
    state = observer.step()
    assert state.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert state.pending_model == "author"
    assert state.pending_status == "ambiguous"
    resumed = bo.BlackBoxObserver(observer.inputs).step()
    assert resumed.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert resumed.pending_model == "author"
    assert calls == [1]


def test_two_observers_share_one_draft_and_reject_pack_drift(tmp_path):
    calls = []
    observer, target, base, state, acceptance, private = make_observer(
        tmp_path, author_call=lambda prompt: calls.append(1) or _author_reply(prompt))
    second = bo.BlackBoxObserver(observer.inputs)
    observer.step()
    second.step()
    assert calls == [1]
    approve_observed(observer, target, base, acceptance)
    (Path(observer.state.pack_path) / "probes/check.py").write_text("raise Exception()")
    assert observer.step().stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert not observer._results_dir().exists()


@requires_sandbox
def test_verified_failures_get_individual_budgets_and_fresh_confirmation(tmp_path, monkeypatch):
    from tools.contest.runner import RunnerReworkQueue

    observer, target, base, state, acceptance, private = make_observer(tmp_path)
    data = json.loads(state.read_bytes())
    for name in ("bad1", "bad2"):
        path, sha = t.clone_candidate(tmp_path, target, name, t.BROKEN)
        data["agents"].append(t.agent_entry(name, path, sha, "clone", base))
    state.write_text(json.dumps(data))
    queue = RunnerReworkQueue(private / "queue.json")
    observer.inputs.runner_queue = queue
    seen = []
    real = ic.run_probe

    def counted(*args, **kwargs):
        seen.append(kwargs["extra_env"]["CANDIDATE_SHA"])
        return real(*args, **kwargs)

    monkeypatch.setattr(ic, "run_probe", counted)
    observer.step()
    approve_observed(observer, target, base, acceptance)
    for _ in range(6):
        observer.step()
    requests = queue.drain(observer.state_reader(), expected_digest=observer.state.pack_digest)
    assert {q["agent"] for q in requests} == {"bad1", "bad2"}
    assert len(requests) == 2
    assert seen.count(data["agents"][0]["commit"]) == 1
    for request in requests:
        assert seen.count(request["old_sha"]) == 2
        assert request["attempt"] == 1
        assert "add returns the sum" in request["message"]
        assert "black-box" not in request["message"]


@requires_sandbox
def test_unreproduced_failure_never_enqueues(tmp_path, monkeypatch):
    from tools.contest.runner import RunnerReworkQueue

    observer, target, base, state, acceptance, private = make_observer(tmp_path)
    path, sha = t.clone_candidate(tmp_path, target, "flaky", t.BROKEN)
    state.write_text(json.dumps({**json.loads(state.read_bytes()),
                                 "agents": [t.agent_entry("flaky", path, sha, "clone", base)]}))
    observer.inputs.runner_queue = RunnerReworkQueue(private / "queue.json")
    real = ic.run_probe
    attempts = []

    def flaky(*args, **kwargs):
        result = real(*args, **kwargs)
        if kwargs["extra_env"]["CANDIDATE_SHA"] == sha:
            attempts.append(1)
            if len(attempts) == 2:
                result["checks"][0]["status"] = result["status"] = "PASS"
        return result

    monkeypatch.setattr(ic, "run_probe", flaky)
    observer.step()
    approve_observed(observer, target, base, acceptance)
    assert observer.step().stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert len(attempts) == 2
    assert not (private / "queue.json").exists()


@requires_sandbox
def test_cli_host_adapter_approval_and_verified_run(tmp_path, monkeypatch):
    from tools.contest import cli, draft

    observer, target, base, state, acceptance, private = make_observer(tmp_path)
    host = tmp_path / "host"
    host.mkdir()
    roster = host / "contest.ini"
    roster.write_text("""[contest]
backend = openrouter
openrouter_llm_profile = sim
gate_llm_profile = writer
draft_llm_profile = writer
blackbox_review_llm_profile = critic
[sim]
model = m
base_url = https://fixture.invalid/v1
api_key = unused
provider_id = p
[writer]
model = author
base_url = https://author.invalid/v1
provider_id = author
[critic]
model = reviewer
base_url = https://review.invalid/v1
provider_id = reviewer
[contest.agent.c1]
model = p/m
""")
    (host / "contest.local.ini").write_text("[writer]\napi_key=x\n[critic]\napi_key=y\n")
    proof = host / "verify"
    proof.write_text("#!/bin/sh\ncat >/dev/null\necho ISOLATED\n")
    proof.chmod(0o700)
    calls = []

    def model(settings, system):
        def answer(prompt):
            calls.append(settings.model)
            assert "add returns the sum" in prompt
            if settings.model == "author":
                assert "fixture contract" in prompt and "RESULT_FILE" in prompt
                return _author_reply(prompt)
            return _reviewer_reply(prompt)
        return answer

    monkeypatch.setattr(draft, "llm_call_for", model)
    from tools.contest import isolation as _isolation

    class _BuiltIn:
        def prove_candidate_denied(self, private_dir, candidate_paths, **kwargs):
            fp = _isolation._fingerprint(
                private_dir, candidate_paths, kwargs.get("hidden_dirs", ()),
                kwargs.get("writable_paths", ()),
                env_paths=kwargs.get("env_paths", ()),
                verifier=kwargs.get("verifier"))
            return _isolation.IsolationProof(ok=True, reason="ok", runtime="bwrap",
                                             fingerprint=fp)

    monkeypatch.setattr(bo, "_built_in_isolation_policy", lambda: _BuiltIn())
    contract = host / "contract"
    contract.write_text("fixture contract")
    common = ["--target", str(target), "--state", str(state), "--observer-dir", str(private),
              "--acceptance-map", str(acceptance), "--roster", str(roster), "--max-steps", "1",
              "--contract", str(contract), "--isolation-check", str(proof)]
    assert cli.main(["observe", "start", *common]) == 2
    saved = bo._read_state(private)
    assert saved.stage == bo.STAGE_AWAITING_APPROVAL
    assert not (private / "results").exists()
    approve = ["observe", "approve", "--state", str(private), "--actor", "op|https://op.invalid|u",
               "--roster", str(roster), "--digest"]
    assert cli.main([*approve, "wrong"]) == 1
    assert cli.main([*approve, saved.pack_digest]) == 0
    assert cli.main(["observe", "resume", *common]) == 0
    assert calls == ["author", "reviewer"]
    report = json.loads((private / "results" / saved.pack_digest / "comparison.json").read_bytes())
    assert report["candidates"][0]["status"] == "PASS"
    assert not (target / "workflow").exists()
