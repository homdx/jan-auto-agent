"""FIX-337 regression guards: durable observer progress and route identity."""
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
import tests.test_contest_blackbox_observer_330 as fixtures  # noqa: E402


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


def _review_reply(verdict="approve", findings=None):
    return json.dumps({
        "verdict": verdict,
        "findings": list(findings or []),
        "covered_acceptance_ids": ["A1"],
    })


def _callback_observer(tmp_path, *, author=None, reviewer=None, monkeypatch=None):
    observer, target, base, state_path, acceptance, private, log = (
        fixtures._auto_inputs(tmp_path))
    observer.inputs.backend = None
    observer.inputs.kilo_backend = None
    observer.inputs.backend_factory = None
    observer.inputs.author_call = author or (lambda prompt: _pack_reply())
    observer.inputs.reviewer_call = reviewer or (lambda prompt: _review_reply())
    return observer, target, base, acceptance, private, log


def test_two_callback_routes_with_revisions_reach_approval_and_clear_pending(tmp_path, monkeypatch):
    authors, reviewers = [], []
    review_calls = {"n": 0}

    def author(prompt):
        authors.append(prompt)
        return _pack_reply()

    def reviewer(prompt):
        reviewers.append(prompt)
        review_calls["n"] += 1
        if review_calls["n"] == 1:
            return _review_reply("revise", ["tighten the assertion"])
        return _review_reply()

    observer, target, base, acceptance, private, _log = _callback_observer(
        tmp_path, author=author, reviewer=reviewer)
    monkeypatch.setattr(ic, "run_blackbox",
                        lambda *a, **k: pytest.fail("probe before approval"))
    state = observer.step()
    assert state.stage == bo.STAGE_AWAITING_APPROVAL
    assert len(state.packs) == 2
    assert state.pending_model == ""
    assert all(entry["status"] == "reviewed" for entry in state.packs.values())
    assert len(authors) == 3  # two initial authors plus one revision
    assert len(reviewers) == 3  # revise, approve, approve


def test_callback_interruption_before_progress_save_requires_reconciliation(tmp_path):
    authors = []

    def author(prompt):
        authors.append(prompt)
        return _pack_reply()

    observer, target, base, acceptance, private, _log = _callback_observer(
        tmp_path, author=author)
    real_save = observer._save

    def crash_before_progress():
        if observer.state.packs and not observer.state.pending_model:
            raise KeyboardInterrupt("crash before durable progress")
        real_save()

    observer._save = crash_before_progress
    with pytest.raises(KeyboardInterrupt):
        observer.step()
    assert len(authors) == 1
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    status = resumed.step()
    assert status.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert len(authors) == 1  # never blindly retry an ambiguous paid call
    assert "reconciliation" in status.reason
    assert "author" in status.reason


def test_callback_interruption_after_progress_save_does_not_repeat_work(tmp_path):
    authors = []

    def author(prompt):
        authors.append(prompt)
        return _pack_reply()

    observer, target, base, acceptance, private, _log = _callback_observer(
        tmp_path, author=author)
    real_save = observer._save

    def crash_after_progress():
        real_save()
        if observer.state.packs and not observer.state.pending_model:
            raise KeyboardInterrupt("crash after durable progress")

    observer._save = crash_after_progress
    with pytest.raises(KeyboardInterrupt):
        observer.step()
    assert len(authors) == 1
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    state = resumed.step()
    assert state.stage == bo.STAGE_AWAITING_APPROVAL
    assert len(state.packs) == 2
    assert len(authors) == 2  # only the second route is authored


def test_revision_outage_resumes_the_revision_not_the_old_review(tmp_path):
    authors = {"n": 0}
    reviews = {"n": 0}

    def author(prompt):
        authors["n"] += 1
        if authors["n"] == 3:
            raise ConnectionError("provider transport dropped during revision")
        return _pack_reply()

    def reviewer(prompt):
        reviews["n"] += 1
        if reviews["n"] == 1:
            return _review_reply("revise", ["tighten the assertion"])
        return _review_reply()

    observer, target, base, acceptance, private, _log = _callback_observer(
        tmp_path, author=author, reviewer=reviewer)
    state = observer.step()
    assert state.stage in (bo.STAGE_DRAFTING, bo.STAGE_REVIEWING)
    assert state.pending_status == "retryable"
    assert state.pending_model == "author"
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    final = resumed.step()
    assert final.stage == bo.STAGE_AWAITING_APPROVAL
    assert len(final.packs) == 2
    assert authors["n"] == 4
    assert reviews["n"] == 3
    assert final.pending_model == ""


def test_retryable_provider_outage_resumes_within_attempt_limits(tmp_path):
    calls = {"author": 0}

    def author(prompt):
        calls["author"] += 1
        if calls["author"] == 1:
            raise ConnectionError("provider transport dropped")
        return _pack_reply()

    observer, target, base, acceptance, private, _log = _callback_observer(
        tmp_path, author=author)
    state = observer.step()
    assert state.stage != bo.STAGE_PACK_REVIEW_REQUIRED
    assert state.pending_model == "author"
    assert state.pending_status == "retryable"
    assert state.pending_attempt == 1
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    final = resumed.step()
    assert final.stage == bo.STAGE_AWAITING_APPROVAL
    assert len(final.packs) == 2
    assert final.pending_model == ""
    assert calls["author"] == 3


def test_retryable_outage_deadline_and_attempt_limits_are_persisted(tmp_path):
    def author(prompt):
        raise ConnectionError("provider transport dropped")

    observer, target, base, acceptance, private, _log = _callback_observer(
        tmp_path, author=author)
    state = observer.step()
    assert state.pending_status == "retryable"
    state.pending_deadline_at = 1.0
    observer._save()
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    held = resumed.step()
    assert held.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert "deadline" in held.reason
    assert held.pending_model == ""

    attempts = tmp_path / "attempts"
    attempts.mkdir()
    observer2, *_ = _callback_observer(attempts, author=author)
    state2 = observer2.step()
    state2.pending_attempt = observer2._model_attempt_limit()
    observer2._save()
    resumed2 = bo.BlackBoxObserver(observer2.inputs, event_source=[])
    held2 = resumed2.step()
    assert held2.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert "exhausted" in held2.reason


def test_malformed_reply_and_rejected_pack_never_become_approved(tmp_path):
    observer, target, base, acceptance, private, _log = _callback_observer(
        tmp_path, author=lambda prompt: "{}")
    state = observer.step()
    assert state.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert not state.packs
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    assert resumed.step().stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert not resumed.state.packs


def test_model_route_and_identity_family_use_identity_normalization():
    route = bo.ModelRoute(" P ", "HTTP://P.INVALID:80/v1/ ", " M ", "high")
    assert route.family == ("p", "http://p.invalid/v1", "m")
    assert route.key == ("p", "http://p.invalid/v1", "m", "high")
    assert route.to_dict()["provider_id"] == " P "  # transport spelling kept
    assert bo._identity_family(
        ic.Identity("P", "http://p.invalid:80/v1/", "M")) == route.family
    other = bo.ModelRoute("p", "http://p.invalid/v1", "m", "low")
    assert other.family == route.family
    assert other.key != route.key  # variant semantics preserved


def test_case_only_family_collision_is_rejected_before_any_model_call(tmp_path):
    author = bo.ModelRoute("p", "https://p.invalid/v1", "same-model")
    reviewer = bo.ModelRoute("P", "https://p.invalid/v1/", "SAME-MODEL")
    assert bo.review_assignments((author,), reviewer_routes=(reviewer,)) == ()

    calls = []
    routes = (
        bo.ModelRoute("p", "https://p.invalid/v1", "same-model", None, "a"),
        bo.ModelRoute("P", "https://p.invalid/v1/", "SAME-MODEL", None, "b"),
    )
    observer, target, base, state_path, acceptance, private, _log = fixtures._auto_inputs(
        tmp_path, routes=routes,
        author=lambda prompt: calls.append(1) or _pack_reply(),
        reviewer=lambda prompt: calls.append(2) or _review_reply())
    observer.inputs.backend_factory = None
    observer.inputs.backend = None
    state = observer.step()
    assert state.stage == bo.STAGE_NOT_RUN
    assert calls == []


def test_launch_snapshot_retains_known_endpoints_and_names_unresolved_routes(tmp_path, monkeypatch):
    from tools.contest.roster import load_roster

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-config"))
    content = json.dumps({"provider": {
        "p": {"options": {"baseURL": "HTTPS://P.INVALID:443/v1/", "apiKey": "SECRET_CANARY"}},
        "q": {"options": {"baseURL": "", "apiKey": "SECRET_CANARY"}},
    }})
    monkeypatch.setenv("KILO_CONFIG_CONTENT", content)
    snapshots = []
    for agents in ((("c1", "p/m"), ("c2", "q/m2")),
                   (("c2", "q/m2"), ("c1", "p/m"))):
        roster_dir = tmp_path / f"roster-{len(snapshots)}"
        roster_dir.mkdir()
        roster = load_roster(fixtures._roster(roster_dir, enabled="true", agents=agents))
        snapshot = bo.launch_snapshot(roster, content)
        snapshots.append(snapshot)
        assert snapshot["endpoints"] == {"p": "https://p.invalid/v1"}
        assert [item["model_id"] for item in snapshot["unresolved"]] == ["m2"]
        assert snapshot["unresolved"][0]["provider_id"] == "q"
        assert "SECRET_CANARY" not in json.dumps(snapshot)
    assert snapshots[0]["endpoints"] == snapshots[1]["endpoints"]


def test_launch_snapshot_keeps_explicit_role_overrides(tmp_path, monkeypatch):
    from tools.contest.roster import load_roster

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-config"))
    roster_path = fixtures._roster(tmp_path, enabled="true", agents=(("c1", "p/m"),))
    roster_path.write_text(roster_path.read_text().replace(
        "[contest]", "[contest]\nblackbox_author_models = writer/a\n"
        "blackbox_reviewer_models = judge/b", 1))
    content = json.dumps({"provider": {
        name: {"options": {"baseURL": f"https://{name}.invalid/v1"}}
        for name in ("p", "writer", "judge")
    }})
    monkeypatch.setenv("KILO_CONFIG_CONTENT", content)
    snapshot = bo.launch_snapshot(load_roster(roster_path), content)
    assert snapshot["endpoints"] == {
        "p": "https://p.invalid/v1",
        "writer": "https://writer.invalid/v1",
        "judge": "https://judge.invalid/v1",
    }
    assert snapshot["unresolved"] == []
    assert [agent["name"] for agent in snapshot["agents"]] == ["c1"]


def test_kilo_backend_interruption_does_not_repeat_paid_session(tmp_path):
    log = []
    observer, target, base, state_path, acceptance, private, log = (
        fixtures._auto_inputs(tmp_path, log=log))
    real_save = observer._save

    def crash_before_progress():
        if observer.state.packs and not observer.state.pending_model:
            raise KeyboardInterrupt("crash before durable progress")
        real_save()

    observer._save = crash_before_progress
    with pytest.raises(KeyboardInterrupt):
        observer.step()
    creates_before = sum(1 for item in log if item[0] == "create")
    assert creates_before == 1
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    status = resumed.step()
    assert status.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert "reconciliation" in status.reason
    assert sum(1 for item in log if item[0] == "create") == creates_before


def test_validation_error_mentioning_timeout_is_not_a_retryable_outage(tmp_path):
    """Invalid pack content stays a terminal review hold, never a resumable outage."""
    assert bo._is_retryable_model_failure(
        ic.PackError("probe 'cli' timeout_sec must be positive")) is False
    assert bo._is_retryable_model_failure(TimeoutError("request timed out")) is True

    class InvalidAuthorBackend(fixtures.FakeBackend):
        def prompt(self, session, text):
            if "Author one version-1 black-box pack" not in text:
                return super().prompt(session, text)
            reply = json.dumps({
                "version": 1,
                "pack_id": "auto",
                "required": True,
                "ticket_sha": "0" * 40,
                "base_sha": "0" * 40,
                "target_profile_sha256": "0" * 64,
                "probes": [{
                    "id": "cli",
                    "argv": ["python3", "probes/check.py"],
                    "timeout_sec": 0,
                    "needs_port": False,
                    "checks": [{"id": "behavior", "expectation": "add(2, 3) == 5",
                                "acceptance_ids": ["A1"]}],
                }],
                "sources": {"probes/check.py": fixtures.t.DEFAULT_PROBE},
            })
            (self.scratch / "reply.json").write_text(reply, encoding="utf-8")
            self.log.append(("prompt", self.scratch.name, len(text)))

    log = []
    observer, target, base, state_path, acceptance, private, log = fixtures._auto_inputs(
        tmp_path, log=log,
        backend=lambda scratch: InvalidAuthorBackend(scratch, log))
    state = observer.step()
    assert state.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert state.pending_model == "author"
    assert state.pending_status == "invalid"
    creates = sum(1 for item in log if item[0] == "create")
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    held = resumed.step()
    assert held.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert not held.packs
    assert sum(1 for item in log if item[0] == "create") == creates


def test_provider_endpoint_lookup_normalizes_provider_key(tmp_path, monkeypatch):
    from tools.contest.roster import load_roster

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-config"))
    monkeypatch.setenv("KILO_CONFIG_CONTENT", json.dumps({"provider": {
        " P ": {"options": {"baseURL": "HTTPS://P.INVALID:443/v1/"}}}}))
    roster = load_roster(fixtures._roster(tmp_path, enabled="true"))
    assert ic._effective_base_url(roster, "p") == "https://p.invalid/v1"
    assert ic._effective_base_url(roster, "P ") == "https://p.invalid/v1"


def test_saved_rejection_is_reused_on_resume_not_re_reviewed(tmp_path):
    """A rejected pack cannot become approved by resuming; its revision runs."""
    authors, reviewers = [], []

    def author(prompt):
        authors.append(prompt)
        return _pack_reply()

    def reviewer(prompt):
        reviewers.append(prompt)
        if len(reviewers) == 1:
            return _review_reply("revise", ["tighten the assertion"])
        return _review_reply()

    observer, target, base, acceptance, private, _log = _callback_observer(
        tmp_path, author=author, reviewer=reviewer)
    real_save = observer._save

    def crash_after_rejection():
        real_save()
        if any(entry.get("status") == "review-required"
               for entry in observer.state.packs.values()) and not observer.state.pending_model:
            raise KeyboardInterrupt("crash after rejected review")

    observer._save = crash_after_rejection
    with pytest.raises(KeyboardInterrupt):
        observer.step()
    assert len(authors) == 2  # both initial authors done
    assert len(reviewers) == 1  # first pack rejected once

    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    final = resumed.step()
    assert final.stage == bo.STAGE_AWAITING_APPROVAL
    assert len(final.packs) == 2
    assert all(entry["status"] == "reviewed" for entry in final.packs.values())
    assert len(authors) == 3  # rejected pack was revised, not re-approved
    assert len(reviewers) == 3  # revised pack and second pack reviewed
    assert max(int(entry.get("author_attempts", 1))
               for entry in final.packs.values()) == 2


def test_old_journal_without_pending_status_loads_and_requires_reconciliation(tmp_path):
    old = {"version": bo.OBSERVER_VERSION, "stage": bo.STAGE_DRAFTING,
           "round_no": 1, "pending_model": "author"}
    state = bo.ObserverState.from_dict(old)
    assert state.pending_model == "author"
    assert state.pending_status == ""
    assert state.pending_attempt == 0
    observer, target, base, acceptance, private, _log = _callback_observer(tmp_path)
    observer._state = state
    with pytest.raises(ic.PackError, match="reconciliation"):
        observer._begin_pending("author")


def test_ambiguous_callback_exception_is_reconciled_without_retry(tmp_path):
    calls = {"n": 0}

    def author(prompt):
        calls["n"] += 1
        raise ValueError("provider accepted request but response was lost")

    observer, *_ = _callback_observer(tmp_path, author=author)
    state = observer.step()
    assert state.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert state.pending_model == "author"
    assert state.pending_status == "ambiguous"
    assert calls["n"] == 1

    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    held = resumed.step()
    assert held.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert held.pending_model == "author"
    assert "reconciliation" in held.reason
    assert calls["n"] == 1


def test_single_model_attempt_limit_is_honored_across_resume(tmp_path):
    calls = {"n": 0}

    def author(prompt):
        calls["n"] += 1
        raise ConnectionError("provider transport unavailable")

    observer, *_ = _callback_observer(tmp_path, author=author)
    observer.inputs.blackbox_author_max_attempts = 1
    state = observer.step()
    assert state.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert "exhausted 1 persisted attempts" in state.reason
    assert calls["n"] == 1

    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    resumed.step()
    assert calls["n"] == 1


def test_not_run_resume_with_pending_model_requires_reconciliation(tmp_path):
    observer, *_ = _callback_observer(tmp_path)
    observer.state.pending_model = "author"
    observer.state.pending_status = "in_flight"
    observer._save()
    observer._set_stage(bo.STAGE_NOT_RUN, reason="temporary preflight failure")

    bo._reopen_not_run_for_resume(observer)
    assert observer.state.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert observer.state.pending_model == "author"
    assert observer.state.pending_status == "ambiguous"
    assert "reconciliation" in observer.state.reason
