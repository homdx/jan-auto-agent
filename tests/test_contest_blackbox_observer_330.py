"""tests/test_contest_blackbox_observer_330.py — WORKFLOW-2C.

The automatic blinded flow: one fresh author session per distinct effective
entrant route, the three-family peer-review ring, one-family NOT RUN before
any model/probe call, sanitized pinned Collect context, digest-bound approval,
and resume without duplicate authors/reviews. Everything is offline: a fake
ContestBackend answers sessions from the prompt and a fake Collect directory
stands in for the host artifact.
"""

from __future__ import annotations

import json
import ast
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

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


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class _Idle:
    def __init__(self, status="idle"):
        self.status = status


class FakeBackend:
    """A ContestBackend whose sessions answer from the prompt text."""

    def __init__(self, scratch, log):
        self.scratch = Path(scratch)
        self.log = log
        self.sessions = []
        self.prompts = []

    def create_session(self, provider_id, model_id, *, rules, title, agent=None, variant=None):
        self.sessions.append({"provider_id": provider_id, "model_id": model_id,
                              "variant": variant, "title": title, "agent": agent})
        self.log.append(("create", provider_id, model_id, variant))
        return SimpleNamespace(id=f"s{len(self.sessions)}", provider_id=provider_id,
                              model_id=model_id, variant=variant,
                              directory=str(self.scratch))

    def prompt(self, session, text):
        self.prompt_text = text
        self.prompts.append(text)
        if "Author one version-1 black-box pack" in text:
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
                    "timeout_sec": 20,
                    "needs_port": False,
                    "checks": [{"id": "behavior", "expectation": "add(2, 3) == 5",
                                "acceptance_ids": ["A1"]}],
                }],
                "sources": {"probes/check.py": t.DEFAULT_PROBE},
            })
        elif "Review this black-box pack" in text:
            reply = json.dumps({"verdict": "approve", "findings": [],
                                "covered_acceptance_ids": ["A1"]})
        else:
            reply = "{}"
        (self.scratch / "reply.json").write_text(reply, encoding="utf-8")
        self.log.append(("prompt", self.scratch.name, len(text)))

    def wait_idle(self, session, timeout, **kwargs):
        return _Idle("idle")

    def close(self):
        pass


def _backend_factory(log, sink=None):
    def factory(scratch):
        backend = FakeBackend(scratch, log)
        if sink is not None:
            sink.append(backend)
        return backend
    return factory


def _collect_dir(tmp_path, base, *, canary=True, stale=False, malformed=False):
    collect = tmp_path / "collect"
    collect.mkdir()
    git_sha = "0" * 40 if stale else base
    (collect / bo.COLLECT_MANIFEST).write_text(json.dumps({
        "collector_version": "2", "generated_at": "2026-01-01T00:00:00Z",
        "git_sha": git_sha, "dirty": False, "file_hashes": {},
    }))
    modules = [{
        "path": "calc.py",
        "public_symbols": [{"name": "add"}],
        "imports": [],
        "language": "python",
        # Free-form prose never reaches a prompt: the sanitizer drops summaries.
        "summary": "SECRET_SUMMARY_CANARY",
    }]
    if canary:
        modules.append({
            "path": "canary_unrelated.py",
            "public_symbols": [{"name": "canary"}],
            "imports": [],
            "language": "python",
            "summary": "SECRET_CANARY_SUMMARY",
        })
    artifact = {
        "modules": modules,
        "test_map": {"calc.py": ["test_calc.py"]},
        "risk_index": [{"path": "calc.py", "score": 10, "loc": 2, "blast_radius": 1,
                        "unguarded_count": 0, "undocumented_fail_open_count": 0,
                        "zero_coverage": False},
                       {"path": "/home/operator/private-risk.py", "score": 999}],
        "top_level_secret_field": "SECRET_TOP_LEVEL_CANARY",
    }
    if malformed:
        (collect / "artifact.json").write_text("{not json")
    else:
        (collect / "artifact.json").write_text(json.dumps(artifact))
    return collect


def _routes():
    return (
        bo.ModelRoute("p", "http://p.invalid/v1", "m", None, "c1"),
        bo.ModelRoute("q", "http://q.invalid/v1", "m2", None, "c2"),
    )


def _auto_inputs(tmp_path, *, routes=None, collect=None, author=None, reviewer=None,
                 backend=None, candidates=None, log=None, sink=None, roster=None):
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    if candidates is None:
        c1, sha1 = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
        c2, sha2 = t.clone_candidate(tmp_path, target, "c2", t.FIXED)
        candidates = [("c1", c1, sha1), ("c2", c2, sha2)]
    effective = routes if routes is not None else _routes()
    agents = [t.agent_entry(name, path, sha, "clone", base,
                           provider=effective[i % len(effective)].provider_id,
                           model=effective[i % len(effective)].model_id)
              for i, (name, path, sha) in enumerate(candidates)]
    state_path = t.make_state(target, target, base, agents)
    acceptance = t.make_acceptance(tmp_path)
    private = tmp_path / "host-private"
    if log is None:
        log = []
    if backend is None:
        backend = _backend_factory(log, sink=sink)
    inputs = bo.ObserverInputs(
        target=target, state_path=state_path, private_dir=private,
        acceptance_map=acceptance, ticket_path=f"epic-tasks/{t.TICKET_NAME}",
        contract="fixture contract", profile=t.PROFILE,
        author_call=author or (lambda prompt: "{}"),
        reviewer_call=reviewer or (lambda prompt: "{}"),
        isolation=bo.RuntimeIsolation(lambda p, c: (True, "")),
        roster=roster, rework_budget=1, enabled=True,
        routes=routes if routes is not None else _routes(),
        backend_factory=backend,
        collect_dir=collect if collect is not None else _collect_dir(tmp_path, base),
    )
    return bo.BlackBoxObserver(inputs, event_source=[]), target, base, state_path, acceptance, private, log


def _collect_blocks(prompts):
    blocks = []
    for prompt in prompts:
        marker = "## Verified Collect context"
        if marker in prompt:
            tail = prompt.split(marker, 1)[1]
            cut = re.search(r"^## ", tail, re.MULTILINE)
            blocks.append((tail[:cut.start()] if cut else tail).strip())
    return blocks


def _approve(observer, target, base, acceptance):
    """Approve every pack in the observer set with entrant identities."""
    from tools.contest.roster import ContestConfig  # noqa: F401  (identity shape only)
    state = observer.state
    routes = [bo.ModelRoute(**e["route"]) for e in state.packs.values()]
    entrants = tuple(ic.Identity(r.provider_id, r.base_url, r.model_id) for r in routes)
    for key, entry in state.packs.items():
        bundle = Path(entry["path"])
        review = ic.read_review(bundle / ic.REVIEW_FILE)
        pins = {
            "round_no": 1, "target": str(target.resolve()),
            "git_common_dir": t.git(target, "rev-parse", "--path-format=absolute",
                                    "--git-common-dir"),
            "ticket_path": f"epic-tasks/{t.TICKET_NAME}",
            "ticket_blob_sha256": t.ticket_blob(target, base),
            "acceptance_map_sha256": ic.load_acceptance_map(acceptance)[1],
            "base_sha": base,
            "target_profile_sha256": t.profile_sha(target, base),
        }
        author = ic.Identity(entry["route"]["provider_id"], entry["route"]["base_url"], entry["route"]["model_id"])
        approver = ic.Identity("human", "http://human", "h")
        ic.approve_pack(bundle, approver, author=author, reviewer=review.reviewer,
                        entrants=entrants, pins=pins, require_complete=True)


# ---------------------------------------------------------------------------
# Config opt-in
# ---------------------------------------------------------------------------

def _roster(tmp_path, *, enabled=None, agents=(("c1", "p/m"), ("c2", "q/m2"))):
    path = tmp_path / "contest.ini"
    lines = ["[contest]", "backend = kilo", "gate_llm_profile = g",
             "draft_llm_profile = g", "blackbox_review_llm_profile = r"]
    if enabled is not None:
        lines.append(f"blackbox_observer_enabled = {enabled}")
    lines += ["[g]", "model = g", "base_url = http://g/v1", "api_key = k",
              "provider_id = g",
              "[r]", "model = r", "base_url = http://r/v1", "api_key = k",
              "provider_id = r"]
    for name, model in agents:
        lines += [f"[contest.agent.{name}]", f"model = {model}", ""]
    path.write_text("\n".join(lines))
    return path


def test_observer_enabled_defaults_off_and_parses_fail_open(tmp_path):
    from tools.contest.roster import load_roster
    def write(name, enabled):
        directory = tmp_path / name
        directory.mkdir()
        return _roster(directory, enabled=enabled)
    off = load_roster(write("off", None))
    assert off.blackbox_observer_enabled is False
    on = load_roster(write("on", "true"))
    assert on.blackbox_observer_enabled is True
    malformed = load_roster(write("bad", "sometimes"))
    assert malformed.blackbox_observer_enabled is False


def test_auto_pin_does_not_require_unused_contest_endpoints(tmp_path, monkeypatch):
    """The saved state pins provider/model, not a route the observer will call."""
    from tools.contest.roster import load_roster

    monkeypatch.delenv("KILO_CONFIG_CONTENT", raising=False)
    observer, target, _base, state_path, acceptance, private, _log = _auto_inputs(tmp_path)
    roster_dir = tmp_path / "roster"
    roster_dir.mkdir()
    roster = _roster(roster_dir, enabled="true",
                     agents=(("c1", "p/m"), ("c2", "q/m2")))
    observer.inputs.roster = load_roster(roster)
    # Private author routes are independent of contestant routes.
    observer.inputs.routes = (
        bo.ModelRoute("sensenova123", "https://sense.invalid/v1", "sensenova-6.9-flash"),
        bo.ModelRoute("nvidia2", "https://nvidia.invalid/v1",
                      "nvidia/nemotron-3.5-super-vl-120b-a12b"),
    )
    observer._pin_round(observer._read_round_state())
    assert observer.state.round_no == 1


def test_pin_round_persists_all_entrant_identities_for_terminal_review_approval(
        tmp_path, monkeypatch):
    """Review-only authoring still pins every contestant for later approval."""
    from tools.contest.roster import load_roster

    monkeypatch.setenv("KILO_CONFIG_CONTENT", json.dumps({"provider": {
        "p": {"options": {"baseURL": "http://p.invalid/v1"}},
        "q": {"options": {"baseURL": "http://q.invalid/v1"}},
    }}))
    observer, _target, _base, _state_path, _acceptance, _private, _log = _auto_inputs(
        tmp_path)
    roster_dir = tmp_path / "roster"
    roster_dir.mkdir()
    roster_path = _roster(roster_dir, enabled="true",
                          agents=(("c1", "p/m"), ("c2", "q/m2")))
    roster = load_roster(roster_path)
    observer.inputs.roster = roster

    observer._pin_round(observer._read_round_state())

    assert observer.state.entrant_identities == [
        {"provider_id": "p", "base_url": "http://p.invalid/v1", "model_id": "m",
         "key": "p|http://p.invalid/v1|m"},
        {"provider_id": "q", "base_url": "http://q.invalid/v1", "model_id": "m2",
         "key": "q|http://q.invalid/v1|m2"},
    ]


# ---------------------------------------------------------------------------
# Routes and the peer ring
# ---------------------------------------------------------------------------

def test_routes_dedupe_identical_slots_keep_variants(monkeypatch):
    from tools.contest.roster import load_roster
    monkeypatch.setenv("KILO_CONFIG_CONTENT", json.dumps({"provider": {
        "p": {"options": {"baseURL": "http://p/v1"}},
        "q": {"options": {"baseURL": "http://q/v1"}},
    }}))
    roster = load_roster(_roster(_tmp(), agents=(
        ("c1", "p/m"), ("c2", "p/m"), ("c3", "p/m@high"), ("c4", "q/m2"))))
    routes = bo.routes_from_config(roster)
    keys = [route.key for route in routes]
    assert len(keys) == len(set(keys))
    # p/m twice collapsed; p/m and p/m@high are distinct routes, one family.
    assert sum(1 for r in routes if r.family == ("p", "http://p/v1", "m")) == 2
    assert any(r.variant == "high" for r in routes)


def test_explicit_blackbox_author_and_reviewer_models_are_independent(tmp_path, monkeypatch):
    """Role-specific routes do not replace the contestant roster."""
    from tools.contest.roster import load_roster
    monkeypatch.setenv("KILO_CONFIG_CONTENT", json.dumps({"provider": {
        "p": {"options": {"baseURL": "https://p.invalid/v1"}},
        "q": {"options": {"baseURL": "https://q.invalid/v1"}},
        "r": {"options": {"baseURL": "https://r.invalid/v1"}},
    }}))
    roster_path = _roster(tmp_path, enabled="true", agents=(
        ("contestant", "p/contestant-model"),))
    roster_text = roster_path.read_text().replace(
        "[g]", "blackbox_author_models = q/author-model\n"
        "blackbox_reviewer_models = r/reviewer-model\n[g]", 1)
    roster_path.write_text(roster_text)
    roster = load_roster(roster_path)
    assert roster.blackbox_author_models == ("q/author-model",)
    assert roster.blackbox_reviewer_models == ("r/reviewer-model",)
    assert [(agent.provider_id, agent.model_id) for agent in roster.agents] == [
        ("p", "contestant-model")]

    authors = bo.routes_from_config(roster, models=",".join(roster.blackbox_author_models))
    reviewers = bo.routes_from_config(roster, models=",".join(roster.blackbox_reviewer_models))
    assignments = bo.review_assignments(authors, reviewer_routes=reviewers)
    assert len(assignments) == 1
    assert assignments[0].author.model_id == "author-model"
    assert assignments[0].reviewer.model_id == "reviewer-model"
    assert assignments[0].author.family != assignments[0].reviewer.family

    target = tmp_path / "target"
    target.mkdir()
    args = SimpleNamespace(
        target=str(target), state=str(tmp_path / "state.json"),
        observer_dir=str(tmp_path / "observer"),
        acceptance_map=str(tmp_path / "acceptance.json"),
        isolation_check=None, profile=None, roster=str(roster_path),
        _workflow_launch=None, models="p/contestant-model", provider=None,
        variant=None, ticket_path=None, contract=None, log=None,
        rework_budget=1, collect_dir=None, collect_config=None, enabled=False,
    )
    wired, _target, _state = bo._observer_from_args(args)
    assert [route.model_id for route in wired.inputs.routes] == ["author-model"]
    assert [route.model_id for route in wired.inputs.reviewer_routes] == ["reviewer-model"]
    assert [(agent.provider_id, agent.model_id) for agent in wired.inputs.roster.agents] == [
        ("p", "contestant-model")]


def test_explicit_reviewer_from_author_family_does_not_assign(tmp_path):
    """A different variant of one model family is still self-review."""
    author = bo.ModelRoute("p", "https://p.invalid/v1", "same-model", "high")
    reviewer = bo.ModelRoute("p", "https://p.invalid/v1", "same-model", "low")
    assert bo.review_assignments((author,), reviewer_routes=(reviewer,)) == ()


def _tmp():
    import tempfile
    return Path(tempfile.mkdtemp())


def test_review_ring_three_families_and_variants():
    routes = (
        bo.ModelRoute("p", "http://p/v1", "m1", None, "a"),
        bo.ModelRoute("q", "http://q/v1", "m2", None, "b"),
        bo.ModelRoute("r", "http://r/v1", "m3", None, "c"),
        bo.ModelRoute("p", "http://p/v1", "m1", "high", "a2"),
        bo.ModelRoute("p", "http://p/v1", "m1", "low", "a3"),
    )
    assignments = bo.review_assignments(routes)
    by_author = {a.author.key: a for a in assignments}
    assert len(assignments) == 5  # one per distinct author route
    assert by_author[("p", "http://p/v1", "m1", None)].reviewer.family == ("r", "http://r/v1", "m3")
    assert by_author[("q", "http://q/v1", "m2", None)].reviewer.family == ("p", "http://p/v1", "m1")
    assert by_author[("r", "http://r/v1", "m3", None)].reviewer.family == ("q", "http://q/v1", "m2")
    # Every model1 variant is reviewed by model3's family, not its own.
    for key, assignment in by_author.items():
        if assignment.author.family == ("p", "http://p/v1", "m1"):
            assert assignment.reviewer.family == ("r", "http://r/v1", "m3")
        assert assignment.author.family != assignment.reviewer.family


def test_one_family_reports_not_run_before_any_model_or_probe():
    log = []
    calls = {"author": 0, "review": 0, "run": 0}
    root = _tmp()
    target, base = t.init_target(root)
    t.tmp_target = (target, base)
    c1, sha1 = t.clone_candidate(root, target, "c1", t.FIXED)
    state_path = t.make_state(root, target, base,
                              [t.agent_entry("c1", c1, sha1, "clone", base)])
    acceptance = t.make_acceptance(root)
    inputs = bo.ObserverInputs(
        target=target, state_path=state_path, private_dir=_tmp() / "private",
        acceptance_map=acceptance, ticket_path=f"epic-tasks/{t.TICKET_NAME}",
        contract="contract", profile=t.PROFILE,
        author_call=lambda prompt: calls.__setitem__("author", calls["author"] + 1) or "{}",
        reviewer_call=lambda prompt: calls.__setitem__("review", calls["review"] + 1) or "{}",
        isolation=bo.RuntimeIsolation(lambda p, c: (True, "")), roster=None,
        enabled=True,
        routes=(bo.ModelRoute("p", "http://p/v1", "m", "high", "a"),
                bo.ModelRoute("p", "http://p/v1", "m", "low", "b")),
        backend_factory=lambda scratch: log.append(("session", scratch)) or FakeBackend(scratch, log),
        collect_dir=_collect_dir(root, base),
    )
    observer = bo.BlackBoxObserver(inputs, event_source=[])
    observer.step()
    assert observer.state.stage == bo.STAGE_NOT_RUN
    assert "at least two distinct model families" in observer.state.reason
    assert calls == {"author": 0, "review": 0, "run": 0}
    assert not log


def test_empty_blackbox_author_routes_stop_before_model_calls():
    root = _tmp()
    target, base = t.init_target(root)
    t.tmp_target = (target, base)
    candidate, sha = t.clone_candidate(root, target, "c1", t.FIXED)
    state_path = t.make_state(root, target, base,
                              [t.agent_entry("c1", candidate, sha, "clone", base)])
    acceptance = t.make_acceptance(root)
    calls = []
    observer = bo.BlackBoxObserver(bo.ObserverInputs(
        target=target, state_path=state_path, private_dir=_tmp() / "private",
        acceptance_map=acceptance, ticket_path=f"epic-tasks/{t.TICKET_NAME}",
        contract="contract", profile=t.PROFILE,
        author_call=lambda prompt: calls.append("author"),
        reviewer_call=lambda prompt: calls.append("review"),
        isolation=bo.RuntimeIsolation(lambda p, c: (True, "")), enabled=True,
        routes=(), collect_dir=_collect_dir(root, base)), event_source=[])
    observer.step()
    assert observer.state.stage == bo.STAGE_NOT_RUN
    assert "no author routes" in observer.state.reason
    assert calls == []


# ---------------------------------------------------------------------------
# Collect gating and sanitization
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mutate", ["missing", "stale", "malformed", "mismatch"])
def test_bad_collect_is_not_run_before_any_model_or_probe(tmp_path, mutate):
    log = []
    calls = {"author": 0, "review": 0, "run": 0}
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    c1, sha1 = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
    c2, sha2 = t.clone_candidate(tmp_path, target, "c2", t.FIXED)
    state_path = t.make_state(target, target, base, [
        t.agent_entry("c1", c1, sha1, "clone", base),
        t.agent_entry("c2", c2, sha2, "clone", base)])
    acceptance = t.make_acceptance(tmp_path)
    if mutate == "missing":
        collect = tmp_path / "no-such-collect"
    elif mutate == "stale":
        collect = _collect_dir(tmp_path, "f" * 40, canary=False)
    elif mutate == "malformed":
        collect = _collect_dir(tmp_path, base, malformed=True)
    else:
        collect = _collect_dir(tmp_path, base)
        (collect / bo.COLLECT_MANIFEST).write_text(json.dumps({"git_sha": "e" * 40}))
    inputs = bo.ObserverInputs(
        target=target, state_path=state_path, private_dir=tmp_path / "private",
        acceptance_map=acceptance, ticket_path=f"epic-tasks/{t.TICKET_NAME}",
        contract="contract", profile=t.PROFILE,
        author_call=lambda prompt: calls.__setitem__("author", calls["author"] + 1) or "{}",
        reviewer_call=lambda prompt: calls.__setitem__("review", calls["review"] + 1) or "{}",
        isolation=bo.RuntimeIsolation(lambda p, c: (True, "")), roster=None,
        enabled=True, routes=_routes(), backend_factory=lambda scratch: log.append(("session", scratch)) or FakeBackend(scratch, log),
        collect_dir=collect,
    )
    observer = bo.BlackBoxObserver(inputs, event_source=[])
    observer.step()
    assert observer.state.stage == bo.STAGE_NOT_RUN
    assert calls == {"author": 0, "review": 0, "run": 0}
    assert not log


def test_collect_context_is_sanitized_and_pinned(tmp_path):
    target, base = t.init_target(tmp_path)
    collect = _collect_dir(tmp_path, base)
    text = bo.collect_context(collect, base, target=target,
                             mentions=["ticket add(2, 3) calc.py"])
    assert "calc.py" in text
    assert "add" in text
    assert "SECRET_SUMMARY_CANARY" not in text
    assert "SECRET_TOP_LEVEL_CANARY" not in text
    assert "canary_unrelated.py" not in text
    assert "/home/operator" not in text
    # Same artifact, same bytes, same digest.
    assert bo.collect_context(collect, base, target=target,
                             mentions=["ticket add(2, 3) calc.py"]) == text
    digest = bo.collect_context_digest(collect, base, target=target,
                                      mentions=["ticket add(2, 3) calc.py"])
    assert len(digest) == 64


# ---------------------------------------------------------------------------
# Automatic flow: authors/reviewers per route, then approval and runs
# ---------------------------------------------------------------------------

def test_auto_flow_authors_per_route_reviews_ring_and_runs_both_packs(tmp_path, monkeypatch):
    log = []
    sink = []
    observer, target, base, state_path, acceptance, private, log = _auto_inputs(
        tmp_path, log=log, sink=sink)
    ran = []

    def fake_run(state, pack, *, target=None, output=None, roster=None, **kwargs):
        ran.append((Path(pack).name, output))
        eligible, _ = ic.eligible_candidates(state, target)
        comparison = {"candidates": [
            {"name": e["name"], "commit": e["commit"], "status": "PASS", "probes": []}
            for e in eligible]}
        Path(output).mkdir(parents=True, exist_ok=True)
        (Path(output) / ic.COMPARISON_JSON).write_text(
            ic.canonical_json(comparison), encoding="utf-8")
        return {"status": "RUN", "comparison": comparison, "reason": ""}

    monkeypatch.setattr(ic, "run_blackbox", fake_run)
    observer.step()  # preflight -> author 2 -> review 2 -> awaiting approval
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL, observer.state.reason
    authors = [entry for entry in observer.state.packs.values()]
    assert len(authors) == 2
    # One fresh author session per distinct route: p/m and q/m2.
    author_sessions = [s for s in log if s[0] == "create"]
    assert len(author_sessions) == 4  # 2 authors + 2 peer reviewers
    assert {(s[1], s[2]) for s in author_sessions} == {
        ("p", "m"), ("q", "m2")}
    # The reviewer of p/m is q/m2 and vice versa (same-family refused by the ring).
    reviews = [e for e in observer.state.packs.values() if e.get("status") == "reviewed"]
    assert len(reviews) == 2
    assert all(e["reviewer"] for e in reviews)
    # Collect context reached both prompts, identically and without canaries.
    prompts = [text for backend in sink for text in backend.prompts]
    blocks = _collect_blocks(prompts)
    assert len(blocks) == 4  # 2 authors + 2 reviewers
    ids = set()
    for block in blocks:
        found = re.search(r"source_sha256: ([0-9a-f]{40})\ndigest: ([0-9a-f]{64})", block)
        assert found, block[:200]
        ids.add(found.groups())
    assert len(ids) == 1  # every author/reviewer got the same pinned bytes
    assert "calc.py" in prompts[0]
    assert "SECRET_SUMMARY_CANARY" not in "".join(prompts)
    assert "SECRET_TOP_LEVEL_CANARY" not in "".join(prompts)
    assert "canary_unrelated.py" not in "".join(prompts)
    # The session instruction is identical for every author, so prompts stay
    # byte-identical across routes.
    author_prompts = [p for p in prompts if "Author one version-1 black-box pack" in p]
    assert len(author_prompts) == 2
    assert author_prompts[0] == author_prompts[1]
    assert all("or save exactly that JSON to reply.json" in prompt
               for prompt in author_prompts)
    # Each reviewer prompt carries its assigned pack, not the other one.
    review_prompts = [p for p in prompts if "Review this black-box pack" in p]
    assert len(review_prompts) == 2
    pack_ids = {entry["pack_id"] for entry in observer.state.packs.values()}
    for prompt in review_prompts:
        present = [pack_id for pack_id in pack_ids if f'"{pack_id}"' in prompt]
        assert len(present) == 1
    _approve(observer, target, base, acceptance)
    observer.step()
    assert observer.state.stage == bo.STAGE_COMPLETE
    assert len(ran) == 2  # one run per approved pack
    for _pack, output in ran:
        assert (Path(output) / ic.COMPARISON_JSON).is_file()


def test_auto_author_host_pins_fields_and_required_policy(tmp_path):
    """The host supplies pins and required policy; authors only write probes."""
    log = []

    class MinimalAuthorBackend(FakeBackend):
        def prompt(self, session, text):
            if "Author one version-1 black-box pack" not in text:
                return super().prompt(session, text)
            # Deliberately omit host-owned schema fields and return `required`
            # with the wrong type. The observer must pin these values itself.
            reply = json.dumps({
                "required": ["model must not decide this"],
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
            (self.scratch / "reply.json").write_text(reply, encoding="utf-8")
            self.log.append(("prompt", self.scratch.name, len(text)))

    observer, _target, base, _state_path, _acceptance, _private, _log = _auto_inputs(
        tmp_path, log=log,
        backend=lambda scratch: MinimalAuthorBackend(scratch, log))

    observer.step()

    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL, observer.state.reason
    assert observer.state.packs
    for entry in observer.state.packs.values():
        pack = ic.load_pack(entry["path"])
        assert pack.required is True
        assert pack.base_sha == base
        assert pack.ticket_sha == observer.state.ticket_blob_sha256
        assert pack.target_profile_sha256 == observer.state.profile_sha256
        assert entry["status"] == "reviewed"


@requires_sandbox
def test_auto_flow_real_runs_both_packs_against_base_and_candidates(tmp_path):
    """End to end without a fake runner: each approved pack runs on the base
    and both exact candidate SHAs; candidates PASS, base shows the old bug."""
    log = []
    sink = []
    observer, target, base, state_path, acceptance, private, log = _auto_inputs(
        tmp_path, log=log, sink=sink)
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    _approve(observer, target, base, acceptance)
    observer.step()
    assert observer.state.stage == bo.STAGE_COMPLETE
    assert len(observer.state.packs) == 2
    for entry in observer.state.packs.values():
        comparison = json.loads((Path(entry["path"]).parent.parent
                                / "results" / entry["digest"] / ic.COMPARISON_JSON)
                               .read_text()) if False else None
    # Results live beside the pack digest under the private results dir.
    results = private / "results"
    assert len(list(results.glob(f"*/{ic.COMPARISON_JSON}"))) == 2
    for path in results.glob(f"*/{ic.COMPARISON_JSON}"):
        comparison = json.loads(path.read_text())
        by_name = {c["name"]: c for c in comparison["candidates"]}
        assert set(by_name) == {"c1", "c2"}
        assert by_name["c1"]["status"] == "PASS"
        assert by_name["c2"]["status"] == "PASS"
        # The base is the `base` column of every row: the old buggy base FAILs,
        # both fixed candidates PASS, so every row is an improvement.
        assert comparison["rows"]
        assert all(row["base"] == "FAIL" and row["candidate"] == "PASS"
                   for row in comparison["rows"])


def test_auto_resume_does_not_reauthor_or_review(tmp_path, monkeypatch):
    log = []
    observer, target, base, state_path, acceptance, private, log = _auto_inputs(tmp_path, log=log)
    monkeypatch.setattr(ic, "run_blackbox", lambda *a, **k: {"status": "RUN",
        "comparison": {"candidates": [{"name": "c1", "commit": "x" * 40,
                                      "status": "PASS", "probes": []}]}})
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    author_sessions = sum(1 for entry in log if entry[0] == "create")
    digest = {k: v["digest"] for k, v in observer.state.packs.items()}
    # Restart from the journal: no new author or reviewer sessions.
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    resumed.step()
    assert resumed.state.stage == bo.STAGE_AWAITING_APPROVAL
    assert sum(1 for entry in log if entry[0] == "create") == author_sessions
    assert {k: v["digest"] for k, v in resumed.state.packs.items()} == digest

def test_malformed_author_result_is_not_promoted(tmp_path, monkeypatch):
    log = []
    calls = {"run": 0}

    class BrokenAuthorBackend(FakeBackend):
        def prompt(self, session, text):
            if "Author one version-1 black-box pack" in text:
                (self.scratch / "reply.json").write_text("{}", encoding="utf-8")
                self.log.append(("prompt", self.scratch.name, len(text)))
                return
            super().prompt(session, text)

    observer, target, base, state_path, acceptance, private, log = _auto_inputs(
        tmp_path, log=log, backend=lambda scratch: BrokenAuthorBackend(scratch, log))
    monkeypatch.setattr(ic, "run_blackbox",
                        lambda *a, **k: calls.__setitem__("run", calls["run"] + 1) or
                        {"status": "RUN", "comparison": {"candidates": []}})
    observer.step()
    assert observer.state.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert calls["run"] == 0
    assert all(entry.get("status") != "reviewed" for entry in observer.state.packs.values())


def test_kilo_session_persists_final_json_text_without_edit_permission(tmp_path):
    """The host persists Kilo's final answer; model file writes stay denied."""
    answer = '{"verdict":"approve"}'

    class TextBackend:
        def create_session(self, provider_id, model_id, *, rules, title, agent=None,
                           variant=None):
            self.rules = rules
            self.agent = agent
            return SimpleNamespace(id="text-session")

        def prompt(self, session, prompt):
            self.prompt_text = prompt

        def wait_idle(self, session, timeout, **kwargs):
            return _Idle("idle")

        def messages(self, session):
            return [{"info": {"role": "assistant"},
                     "parts": [{"type": "text", "text": answer}]}]

    observer, *_ = _auto_inputs(tmp_path)
    observer._pinned_project_sources = {"src/public_api.py": "def public_api(): return 1\n"}
    observer._auto_context_cache = "## Verified Collect context\npublic_api"
    backend = TextBackend()
    scratch = tmp_path / "private" / "session"
    reply, _meta = observer._run_session(
        bo.ModelRoute("p", "https://p.invalid/v1", "m", None, "p/m"),
        "Return a pack JSON.", scratch, backend=backend, role="reviewer")
    assert reply == answer
    assert (scratch / "reply.json").read_text() == answer
    assert "final assistant response only" in backend.prompt_text
    assert (scratch / "project/src/public_api.py").read_text() == "def public_api(): return 1\n"
    assert (scratch / "collect-context.md").read_text() == observer._auto_context_cache
    assert (scratch / "project/src/public_api.py").stat().st_mode & 0o222 == 0
    assert any(rule == {"permission": "read", "pattern": "project/**",
                        "action": "allow"} for rule in backend.rules)
    assert any(rule == {"permission": "read", "pattern": "collect-context.md",
                        "action": "allow"} for rule in backend.rules)
    assert not any(rule["permission"] == "edit" and rule["action"] == "allow"
                   for rule in backend.rules)
    assert not any(rule["permission"] == "bash" and rule["action"] == "allow"
                   for rule in backend.rules)
    assert backend.agent == "ask"


def test_kilo_author_can_write_private_scratch_but_not_project_context(tmp_path):
    """Kilo can build a pack in scratch while pinned inputs stay read-only."""
    answer = '{"pack_id":"p","probes":[],"sources":{}}'

    class TextBackend:
        def create_session(self, provider_id, model_id, *, rules, title, agent=None,
                           variant=None):
            self.rules = rules
            self.agent = agent
            return SimpleNamespace(id="author-session")

        def prompt(self, session, prompt):
            self.prompt_text = prompt

        def wait_idle(self, session, timeout, **kwargs):
            return _Idle("idle")

        def messages(self, session):
            return [{"info": {"role": "assistant"},
                     "parts": [{"type": "text", "text": answer}]}]

    observer, *_ = _auto_inputs(tmp_path)
    backend = TextBackend()
    scratch = tmp_path / "private" / "author"
    reply, _meta = observer._run_session(
        bo.ModelRoute("p", "https://p.invalid/v1", "m"), "Return a pack JSON.",
        scratch, backend=backend, role="author")
    assert reply == answer
    assert backend.agent == "ask"
    assert "save exactly that JSON to reply.json" in backend.prompt_text
    allowed_edits = [rule["pattern"] for rule in backend.rules
                     if rule["permission"] == "edit" and rule["action"] == "allow"]
    scratch_path = str(scratch.resolve())
    assert allowed_edits == [scratch_path.lstrip("/") + "/**", scratch_path + "/**"]
    denied_edits = [rule["pattern"] for rule in backend.rules
                    if rule["permission"] == "edit" and rule["action"] == "deny"]
    assert {"project/**", "collect-context.md", scratch_path.lstrip("/") + "/project/**",
            scratch_path.lstrip("/") + "/collect-context.md"}.issubset(set(denied_edits))
    assert backend.rules.index(next(rule for rule in backend.rules
                                    if rule["permission"] == "edit"
                                    and rule["pattern"] == scratch_path.lstrip("/") + "/**")) < backend.rules.index(
        next(rule for rule in backend.rules if rule["permission"] == "*"))
    assert not any(rule["permission"] == "bash" and rule["action"] == "allow"
                   for rule in backend.rules)


def test_pack_session_timeout_uses_shared_deadline_without_five_minute_cap(tmp_path):
    observer, *_ = _auto_inputs(tmp_path)
    assert observer._remaining_pack_seconds(time.time() + 600) > 300


def test_terminal_review_only_authors_and_reviews_but_never_runs_probes(
        tmp_path, monkeypatch):
    """Closed rounds may prepare packs for review; probes still need isolation."""
    log = []
    observer, target, base, state_path, acceptance, _private, _log = _auto_inputs(
        tmp_path, log=log)
    observer.inputs.isolation = None
    observer.inputs.terminal_review_only = True
    # Built-in isolation is now auto-discovered by WORKFLOW-5.  Keep this
    # terminal-only scenario deterministic: it tests missing configured proof.
    monkeypatch.setattr(bo, "check_isolation",
                        lambda *args, **kwargs: (False, "no isolation verifier configured"))
    probe_calls = []
    monkeypatch.setattr(ic, "run_blackbox", lambda *a, **k: probe_calls.append(a))

    observer.step()
    observer.step()  # reconcile the reviewed pack and write the pre-run NOT RUN report
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    assert len(observer.state.packs) == 2
    assert sum(1 for entry in log if entry[0] == "create") == 4
    assert observer.state.isolated is False
    assert "review-only mode" in observer.state.reason
    pending_reports = list((_private / "results").glob("*/" + ic.REVIEW_REPORT_JSON))
    assert len(pending_reports) == 2
    assert all(json.loads(path.read_text())["status"] == "NOT RUN"
               for path in pending_reports)

    _approve(observer, target, base, acceptance)
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    assert "probe execution held" in observer.state.reason
    assert probe_calls == []
    assert all("isolation" in json.loads(path.read_text())["reason"].lower()
               for path in pending_reports)


def test_reviewer_findings_return_to_author_with_bounded_resubmission(tmp_path):
    """A rejected pack is revised by its author, then reviewed again."""
    log, review_count = [], {}

    class RevisionBackend(FakeBackend):
        def prompt(self, session, text):
            self.prompt_text = text
            self.prompts.append(text)
            if "Review this black-box pack" in text:
                key = self.scratch.name
                review_count[key] = review_count.get(key, 0) + 1
                verdict = "revise" if review_count[key] == 1 else "approve"
                reply = json.dumps({
                    "verdict": verdict,
                    "findings": (["Use only the documented public operation."]
                                 if verdict == "revise" else []),
                    "covered_acceptance_ids": ["A1"],
                })
            else:
                reply = json.dumps({
                    "version": 1, "pack_id": "auto", "required": True,
                    "ticket_sha": "0" * 40, "base_sha": "0" * 40,
                    "target_profile_sha256": "0" * 64, "probes": [{
                        "id": "cli", "argv": ["python3", "probes/check.py"],
                        "timeout_sec": 20, "needs_port": False,
                        "checks": [{"id": "behavior", "expectation": "public API works",
                                    "acceptance_ids": ["A1"]}],
                    }],
                    "sources": {"probes/check.py": t.DEFAULT_PROBE},
                })
            (self.scratch / "reply.json").write_text(reply, encoding="utf-8")
            self.log.append(("prompt", self.scratch.name, len(text)))

    def factory(scratch):
        return RevisionBackend(scratch, log)

    observer, *_ = _auto_inputs(tmp_path, log=log, backend=factory)
    observer.inputs.blackbox_author_max_attempts = 2
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL, observer.state.reason
    assert all(entry["author_attempts"] == 2
               for entry in observer.state.packs.values())
    assert all(entry["status"] == "reviewed"
               for entry in observer.state.packs.values())


def test_blackbox_revision_limit_stops_after_configured_total_attempts(tmp_path):
    log = []

    class AlwaysRejectBackend(FakeBackend):
        def prompt(self, session, text):
            if "Review this black-box pack" in text:
                reply = json.dumps({"verdict": "revise",
                                    "findings": ["Fix public behavior check."],
                                    "covered_acceptance_ids": ["A1"]})
                (self.scratch / "reply.json").write_text(reply, encoding="utf-8")
                self.log.append(("prompt", self.scratch.name, len(text)))
                return
            super().prompt(session, text)

    observer, *_ = _auto_inputs(
        tmp_path, log=log,
        backend=lambda scratch: AlwaysRejectBackend(scratch, log))
    observer.inputs.blackbox_author_max_attempts = 1
    observer.step()
    assert observer.state.stage == bo.STAGE_PACK_REVIEW_REQUIRED
    assert all(entry["author_attempts"] == 1
               for entry in observer.state.packs.values())
    assert any(entry["status"] == "review-required"
               for entry in observer.state.packs.values())
    assert all(entry["author_attempts"] <= 1
               for entry in observer.state.packs.values())


def test_resume_rechecks_old_reviewed_pack_and_returns_source_finding_to_author(tmp_path):
    log = []
    observer, *_ = _auto_inputs(tmp_path, log=log)
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    key, entry = next(iter(observer.state.packs.items()))
    bundle = Path(entry["path"])
    source = bundle / "probes" / "check.py"
    source.write_text("from tests.test_private import helper\n", encoding="utf-8")
    entry["digest"] = ic.pack_content_hash(bundle)
    entry["author_attempts"] = 1
    entry["status"] = "reviewed"
    observer.state.pack_digest = entry["digest"]
    observer.state.pack_path = str(bundle)
    observer.state.packs[key] = entry
    observer._save()

    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    updated = observer.state.packs[key]
    assert updated["author_attempts"] == 2
    assert "tests.test_private" not in (
        Path(updated["path"]) / "probes" / "check.py").read_text(encoding="utf-8")


def test_resume_rechecks_old_reviewed_pack_and_returns_syntax_finding_to_author(tmp_path):
    log = []
    observer, *_ = _auto_inputs(tmp_path, log=log)
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    key, entry = next(iter(observer.state.packs.items()))
    bundle = Path(entry["path"])
    (bundle / "probes" / "check.py").write_text(
        "if ',' in item and ('\n' in item:\n    pass\n", encoding="utf-8")
    entry["digest"] = ic.pack_content_hash(bundle)
    entry["author_attempts"] = 1
    entry["status"] = "reviewed"
    observer.state.pack_digest = entry["digest"]
    observer.state.pack_path = str(bundle)
    observer.state.packs[key] = entry
    observer._save()

    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    updated = observer.state.packs[key]
    assert updated["author_attempts"] == 2
    source = (Path(updated["path"]) / "probes" / "check.py").read_text(encoding="utf-8")
    ast.parse(source)


def test_probe_review_rejects_direct_import_of_target_test_module(tmp_path):
    """A model reviewer cannot approve a probe that imports private tests."""
    with pytest.raises(ic.PackError, match="imports private test module"):
        ic._reject_private_test_imports({
            "probes/check.py": "from tests.test_private import helper\n"})


def test_probe_review_rejects_python_syntax_error_before_model_review():
    with pytest.raises(ic.PackError, match="invalid Python syntax.*line"):
        ic._reject_private_test_imports({
            "probes/check.py": "if ',' in item and ('\n' in item:\n    pass\n"})


def test_kilo_session_retries_invalid_json_schema_once_in_same_session(tmp_path):
    observer, *_ = _auto_inputs(tmp_path)
    invalid = '{"version":1,"probes":[]}'
    valid = json.dumps({
        "version": 1, "pack_id": "auto", "required": True,
        "ticket_sha": "0" * 40, "base_sha": "0" * 40,
        "target_profile_sha256": "0" * 64, "probes": [{
            "id": "cli", "argv": ["python3", "probes/check.py"],
            "timeout_sec": 20, "needs_port": False,
            "checks": [{"id": "behavior", "expectation": "works",
                        "acceptance_ids": ["A1"]}],
        }], "sources": {"probes/check.py": t.DEFAULT_PROBE},
    })

    class RetryBackend:
        def __init__(self):
            self.prompts = []
            self.calls = 0
            self.session = SimpleNamespace(id="same-session")

        def create_session(self, *args, **kwargs):
            return self.session

        def prompt(self, session, text):
            assert session is self.session
            self.prompts.append(text)
            (scratch / "reply.json").write_text(
                invalid if len(self.prompts) == 1 else valid, encoding="utf-8")

        def wait_idle(self, session, timeout, **kwargs):
            self.calls += 1
            return _Idle("idle")

    scratch = tmp_path / "private" / "retry"
    backend = RetryBackend()
    observer._auto_context_cache = ""
    route = bo.ModelRoute("p", "https://p.invalid/v1", "m", None, "p/m")
    reply, meta = observer._run_session(
        route, "Author the complete pack.", scratch, backend=backend, role="author",
        validate_reply=lambda value: ic.validate_draft_reply(
            value, pack_id="auto", require_complete=True))
    assert reply == valid
    assert meta["retry_count"] == 1
    assert len(backend.prompts) == backend.calls == 2
    assert "Author the complete pack." in backend.prompts[1]
    assert "Validation error:" in backend.prompts[1]
    assert invalid in backend.prompts[1]


def test_kilo_session_retries_invalid_probe_python_syntax_in_same_session(tmp_path):
    observer, *_ = _auto_inputs(tmp_path)
    invalid = json.dumps({
        "version": 1, "pack_id": "auto", "required": True,
        "ticket_sha": "0" * 40, "base_sha": "0" * 40,
        "target_profile_sha256": "0" * 64, "probes": [{
            "id": "cli", "argv": ["python3", "probes/check.py"],
            "timeout_sec": 20, "needs_port": False,
            "checks": [{"id": "behavior", "expectation": "works",
                        "acceptance_ids": ["A1"]}],
        }], "sources": {"probes/check.py": "if True print('broken')\n"},
    })
    valid = json.dumps({
        "version": 1, "pack_id": "auto", "required": True,
        "ticket_sha": "0" * 40, "base_sha": "0" * 40,
        "target_profile_sha256": "0" * 64, "probes": [{
            "id": "cli", "argv": ["python3", "probes/check.py"],
            "timeout_sec": 20, "needs_port": False,
            "checks": [{"id": "behavior", "expectation": "works",
                        "acceptance_ids": ["A1"]}],
        }], "sources": {"probes/check.py": t.DEFAULT_PROBE},
    })

    class SyntaxRetryBackend:
        def __init__(self):
            self.prompts = []

        def create_session(self, *args, **kwargs):
            return SimpleNamespace(id="same-session")

        def prompt(self, session, text):
            self.prompts.append(text)
            (scratch / "reply.json").write_text(
                invalid if len(self.prompts) == 1 else valid, encoding="utf-8")

        def wait_idle(self, session, timeout, **kwargs):
            return _Idle("idle")

    scratch = tmp_path / "private" / "syntax-retry"
    backend = SyntaxRetryBackend()
    observer._auto_context_cache = ""
    reply, meta = observer._run_session(
        bo.ModelRoute("p", "https://p.invalid/v1", "m", None, "p/m"),
        "Author the complete pack.", scratch, backend=backend, role="author",
        validate_reply=lambda value: ic.validate_draft_reply(
            value, pack_id="auto", require_complete=True))
    assert reply == valid
    assert meta["retry_count"] == 1
    assert "invalid Python syntax" in backend.prompts[1]
    assert invalid in backend.prompts[1]


def test_kilo_session_stops_after_one_invalid_json_retry(tmp_path):
    observer, *_ = _auto_inputs(tmp_path)

    class AlwaysInvalidBackend:
        def __init__(self):
            self.prompts = []

        def create_session(self, *args, **kwargs):
            return SimpleNamespace(id="same-session")

        def prompt(self, session, text):
            self.prompts.append(text)
            (scratch / "reply.json").write_text("{bad json", encoding="utf-8")

        def wait_idle(self, session, timeout, **kwargs):
            return _Idle("idle")

    scratch = tmp_path / "private" / "always-invalid"
    backend = AlwaysInvalidBackend()
    with pytest.raises(ic.PackError, match="remained invalid after one retry"):
        observer._run_session(
            bo.ModelRoute("p", "https://p.invalid/v1", "m", None, "p/m"),
            "Return JSON.", scratch, backend=backend, role="reviewer")
    assert len(backend.prompts) == 2
    assert "{bad json" in backend.prompts[1]


def test_resume_reopens_not_run_without_dropping_existing_pack_evidence(tmp_path):
    observer, *_ = _auto_inputs(tmp_path)
    observer.state.stage = bo.STAGE_NOT_RUN
    observer.state.packs = {"author-route": {"status": "reviewed", "digest": "d"}}
    before = dict(observer.state.packs)
    bo._reopen_not_run_for_resume(observer)
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    assert observer.state.packs == before
    assert "corrected preflight input" in observer.state.reason


def test_author_revision_gets_fresh_bounded_window_after_human_wait(tmp_path):
    observer, *_ = _auto_inputs(tmp_path)
    observer.step()
    key, entry = next(iter(observer.state.packs.items()))
    entry["author_deadline_at"] = time.time() - 10
    observer.inputs.backend_factory = None
    observer.inputs.author_call = _author_reply
    revised = observer._revise_pack(
        key, entry, SimpleNamespace(findings=("fix the syntax",)),
        observer._auto_context())
    assert revised["author_attempts"] == 2
    assert revised["author_deadline_at"] > time.time()
    assert revised["author_deadline_at"] - time.time() <= (
        observer.inputs.blackbox_author_deadline_sec + 1)


def test_author_session_extends_deadline_on_scratch_changes_with_warning(tmp_path, caplog):
    observer, *_ = _auto_inputs(tmp_path)
    observer.inputs.roster = SimpleNamespace(turn_extend_sec=60, turn_max_sec=1200)
    scratch = tmp_path / "private" / "working-author"

    class ProgressBackend:
        def create_session(self, *args, **kwargs):
            return SimpleNamespace(id="progress-session")

        def prompt(self, session, text):
            (scratch / "work.py").write_text("# progress\n", encoding="utf-8")
            (scratch / "reply.json").write_text('{"ok":true}', encoding="utf-8")

        def wait_idle(self, session, timeout, *, on_deadline, **kwargs):
            self.grant = on_deadline(timeout)
            return _Idle("idle")

    backend = ProgressBackend()
    _reply, meta = observer._run_session(
        bo.ModelRoute("p", "https://p.invalid/v1", "m", None, "p/m"),
        "Write JSON.", scratch, backend=backend, role="author", timeout=300,
        extension_deadline_at=time.time() + 300)
    assert backend.grant == 60
    assert meta["deadline_extension_sec"] == 60
    assert "scratch files changed; extending deadline by 60s" in caplog.text


def test_pinned_project_context_reads_ticket_files_from_base_and_excludes_tests(tmp_path):
    observer, target, _base, *_rest = _auto_inputs(tmp_path)
    sources = observer._ticket_project_sources(
        "**File:** `calc.py`, `tests/test_calc.py`, `agents.ini`\n")
    assert "calc.py" in sources
    assert "tests/test_calc.py" not in sources
    assert "agents.ini" not in sources
    assert "def add" in sources["calc.py"]


def test_review_prompt_requests_static_review_and_empty_findings_on_approval():
    pack = ic.BlackBoxPack(
        version=1, pack_id="p", required=True, ticket_sha="t", base_sha="b",
        target_profile_sha256="h", probes=(ic.Probe(
            id="p1", argv=("python3", "probes/check.py"), timeout_sec=10,
            needs_port=False, checks=(ic.Check("c1", "public behavior", ("A1",)),)),))
    prompt = ic.build_review_prompt(
        "Ticket", ["A1"], pack, {"probes/check.py": "print('probe')\n"})
    assert "Review statically; do not execute" in prompt
    assert "Candidate code and CANDIDATE_ROOT are not provided" in prompt
    assert "Use an empty findings array when verdict is approve" in prompt
    assert "Findings are only concrete blocking defects" in prompt
    assert "not a tar/zip archive" in prompt


def test_author_prompt_explains_pack_manifest_and_source_format():
    prompt = ic.build_draft_prompt("Ticket", ["A1"], "public API", "profile")
    assert "not a tar or zip archive" in prompt
    assert "complete source map" in prompt
    assert "they are not instructions for this authoring session" in prompt
    assert "When run later, the generated probe must read" in prompt


def test_changed_pack_invalidates_approval_and_blocks_run(tmp_path, monkeypatch):
    log = []
    sink = []
    calls = {"run": 0}
    observer, target, base, state_path, acceptance, private, log = _auto_inputs(
        tmp_path, log=log, sink=sink)
    monkeypatch.setattr(ic, "run_blackbox",
                        lambda *a, **k: calls.__setitem__("run", calls["run"] + 1) or
                        {"status": "RUN", "comparison": {"candidates": []}})
    observer.step()
    _approve(observer, target, base, acceptance)
    # Change one approved pack's bytes: its digest and cached result are void.
    bundle = Path(next(iter(observer.state.packs.values()))["path"])
    (bundle / "probes" / "check.py").write_text((bundle / "probes" / "check.py").read_text()
                                               + "\n# changed\n")
    observer.step()
    # A changed approved pack invalidates its digest: it cannot run, and the
    # observer refuses rather than executing stale bytes.
    assert observer.state.stage in (bo.STAGE_PACK_REVIEW_REQUIRED, bo.STAGE_NOT_RUN)
    assert calls["run"] == 0


def test_disabled_observer_makes_zero_side_sessions_or_probes(tmp_path, monkeypatch):
    """The config key defaults off: with it off there is one injected-call
    single-pack flow and no backend session or probe."""
    log = []
    sink = []
    target, base = t.init_target(tmp_path)
    t.tmp_target = (target, base)
    c1, sha1 = t.clone_candidate(tmp_path, target, "c1", t.FIXED)
    c2, sha2 = t.clone_candidate(tmp_path, target, "c2", t.FIXED)
    state_path = t.make_state(target, target, base, [
        t.agent_entry("c1", c1, sha1, "clone", base, provider="p", model="m"),
        t.agent_entry("c2", c2, sha2, "clone", base, provider="q", model="m2")])
    acceptance = t.make_acceptance(tmp_path)
    inputs = bo.ObserverInputs(
        target=target, state_path=state_path, private_dir=tmp_path / "private",
        acceptance_map=acceptance, ticket_path=f"epic-tasks/{t.TICKET_NAME}",
        contract="contract", profile=t.PROFILE,
        author_call=lambda prompt: _author_reply(prompt),
        reviewer_call=lambda prompt: _reviewer_reply(prompt),
        isolation=bo.RuntimeIsolation(lambda p, c: (True, "")), roster=None,
        enabled=False, routes=_routes(),
        backend_factory=lambda scratch: log.append(("session", scratch)) or FakeBackend(scratch, log),
        collect_dir=_collect_dir(tmp_path, base))
    observer = bo.BlackBoxObserver(inputs, event_source=[])
    ran = []

    def fake_run(*a, **k):
        ran.append(1)
        return {"status": "RUN", "comparison": {"candidates": []}}

    import tools.contest.interface_check as ic_mod
    original = ic_mod.run_blackbox
    ic_mod.run_blackbox = fake_run
    try:
        observer.step()  # draft -> review -> awaiting approval with one pack
        assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
        assert len(observer.state.packs) == 0
        assert log == []
        # Approval is still required before the single legacy pack runs.
        bundle = Path(observer.state.pack_path)
        review = ic.read_review(bundle / ic.REVIEW_FILE)
        pins = {
            "round_no": 1, "target": str(target.resolve()),
            "git_common_dir": t.git(target, "rev-parse", "--path-format=absolute",
                                    "--git-common-dir"),
            "ticket_path": f"epic-tasks/{t.TICKET_NAME}",
            "ticket_blob_sha256": t.ticket_blob(target, base),
            "acceptance_map_sha256": ic.load_acceptance_map(acceptance)[1],
            "base_sha": base, "target_profile_sha256": t.profile_sha(target, base),
        }
        ic.approve_pack(bundle, ic.Identity("human", "http://human", "h"),
                        author=ic.Identity("author", "http://author", "a"),
                        reviewer=ic.Identity("reviewer", "http://review", "r"),
                        entrants=[ic.Identity("p", "", "m"), ic.Identity("q", "", "m2")],
                        pins=pins, require_complete=True)
        observer.step()
        assert len(ran) == 1
        assert log == []  # still no side sessions
    finally:
        ic_mod.run_blackbox = original


def test_review_map_and_route_mapping_aliases():
    routes = (
        bo.ModelRoute("p", "http://p/v1", "m1", None, "a"),
        bo.ModelRoute("q", "http://q/v1", "m2", None, "b"),
    )
    mapping = bo.review_map(routes)
    assert mapping == {("p", "http://p/v1", "m1", None): ("q", "http://q/v1", "m2", None),
                      ("q", "http://q/v1", "m2", None): ("p", "http://p/v1", "m1", None)}
    author, reviewer = next(iter(bo.review_assignments(routes)))
    assert author.model_id == "m1" and reviewer.model_id == "m2"
    # Route mappings may use the provider/endpoint/model spellings.
    routed = bo.routes_from_identities([
        {"provider": "p", "endpoint": "http://p/v1", "model": "m1"},
        {"provider_id": "q", "base_url": "http://q/v1", "model_id": "m2"},
    ])
    assert [route.family for route in routed] == [("p", "http://p/v1", "m1"),
                                                 ("q", "http://q/v1", "m2")]


@requires_sandbox
def test_auto_flow_with_roster_and_peer_identities(tmp_path, monkeypatch):
    """With a roster, the effective routes come from it and the run accepts a
    pack whose author/reviewer are entrant routes (peer review), not the
    configured draft/review profiles."""
    from tools.contest.roster import load_roster
    monkeypatch.setenv("KILO_CONFIG_CONTENT", json.dumps({"provider": {
        "p": {"options": {"baseURL": "http://p/v1"}},
        "q": {"options": {"baseURL": "http://q/v1"}},
    }}))
    roster_path = tmp_path / "contest.ini"
    roster_path.write_text("\n".join([
        "[contest]", "backend = kilo", "gate_llm_profile = g",
        "draft_llm_profile = g", "blackbox_review_llm_profile = r",
        "[g]", "model = g", "base_url = http://g/v1", "api_key = k",
        "provider_id = g",
        "[r]", "model = r", "base_url = http://r/v1", "api_key = k",
        "provider_id = r",
        "[contest.agent.c1]", "model = p/m", "",
        "[contest.agent.c2]", "model = q/m2", "",
    ]))
    config = load_roster(roster_path)
    routes = bo.routes_from_config(config)
    assert [route.family for route in routes] == [
        ("p", "http://p/v1", "m"), ("q", "http://q/v1", "m2")]
    log = []
    sink = []
    observer, target, base, state_path, acceptance, private, log = _auto_inputs(
        tmp_path, log=log, sink=sink, roster=config, routes=routes)
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    _approve(observer, target, base, acceptance)
    observer.step()
    assert observer.state.stage == bo.STAGE_COMPLETE
    results = private / "results"
    comparisons = list(results.glob(f"*/{ic.COMPARISON_JSON}"))
    assert len(comparisons) == 2
    handoffs = list(results.glob("*/review-handoff.md"))
    assert len(handoffs) == 2
    assert all("Prompt for the independent reviewer" in path.read_text()
               and str(results) in path.read_text() for path in handoffs)
    for path in comparisons:
        comparison = json.loads(path.read_text())
        assert {c["name"]: c["status"] for c in comparison["candidates"]} == {
            "c1": "PASS", "c2": "PASS"}
    # The redacted aggregate is PASS for a candidate only across every pack.
    aggregate = {entry["candidate"]: entry
                for entry in bo.redacted_status(observer.state)["blackbox_status"]}
    assert set(aggregate) == {"c1", "c2"}
    assert all(entry["status"] == "PASS" and len(entry["packs"]) == 2
               for entry in aggregate.values())


def test_blackbox_wait_logs_minute_heartbeat_and_final_state(tmp_path, caplog):
    """Long Kilo waits expose role, model, state and elapsed time in console logs."""
    import logging

    observer, *_ = _auto_inputs(tmp_path)
    observer._state.round_no = 184
    observer.inputs.status_interval_sec = 0.02

    class SlowBackend:
        def wait_idle(self, session, timeout, **kwargs):
            time.sleep(0.055)
            return _Idle("idle")

    with caplog.at_level(logging.INFO, logger=bo.__name__):
        result = observer._wait_idle_with_heartbeat(
            SlowBackend(), object(), 1, route=_routes()[0], role="reviewer")

    assert result.status == "idle"
    assert "round 184 blackbox REVIEWER" in caplog.text
    assert "WAITING elapsed" in caplog.text
    assert "IDLE elapsed" in caplog.text


@requires_sandbox
def test_cli_approval_preserves_routes_and_runs_all_packs(tmp_path):
    from tools.contest import cli

    sink = []
    observer, _, _, _, _, private, _ = _auto_inputs(tmp_path, sink=sink)
    observer.step()
    args = ["observe", "approve", "--state", str(private), "--actor", "op|https://op.invalid|u"]
    second = list(observer.state.packs.values())[1]
    assert cli.main([*args, "--pack-id", second["pack_id"]]) == 0
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL
    reports = list((private / "results").glob("*/" + ic.REVIEW_REPORT_JSON))
    assert len(reports) == 2
    assert all(json.loads(path.read_text())["status"] == "NOT RUN" for path in reports)
    assert cli.main([*args, "--all"]) == 0
    observer.step()
    assert observer.state.stage == bo.STAGE_COMPLETE, observer.state.reason
    assert len(sink) == 4  # one backend per session, including peer reviews
    assert all(len(b.sessions) == 1 for b in sink)


@pytest.mark.parametrize("change", ["routes", "collect", "dirty"])
def test_resume_preserves_original_evidence(tmp_path, change):
    observer, _, _, _, _, _, log = _auto_inputs(tmp_path)
    observer.step()
    pinned = observer.state.routes_digest, observer.state.collect_sha256
    before = len(log)
    if change == "routes":
        observer.inputs.routes = tuple(reversed(observer.inputs.routes))
    else:
        path = observer.inputs.collect_dir / ("artifact.json" if change == "collect" else bo.COLLECT_MANIFEST)
        data = json.loads(path.read_text())
        if change == "collect":
            data["modules"][0]["public_symbols"][0]["name"] = "changed"
        else:
            data["dirty"] = True
        path.write_text(json.dumps(data))
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    resumed.step()
    assert resumed.state.stage == bo.STAGE_NOT_RUN
    assert (resumed.state.routes_digest, resumed.state.collect_sha256) == pinned
    assert len(log) == before


def test_partial_matrix_and_withdrawn_approval_never_pass(tmp_path, monkeypatch):
    observer, target, base, _, acceptance, _, _ = _auto_inputs(tmp_path)
    observer.step()
    _approve(observer, target, base, acceptance)
    calls = []

    def partial(state, pack, **kwargs):
        calls.append(pack)
        cells = [dict(name=e["name"], commit=e["commit"], status="PASS", probes=[])
                 for e in ic.eligible_candidates(state, target)[0]]
        return {"status": "RUN", "comparison": {"candidates": cells[len(calls)-1:]}}

    monkeypatch.setattr(ic, "run_blackbox", partial)
    observer.step()
    assert observer.state.stage == bo.STAGE_RUNNING
    assert {e["candidate"]: e["status"] for e in observer.state.blackbox_status} == {
        "c1": "NOT RUN", "c2": "PASS"}
    (Path(calls[0]) / ic.APPROVAL_FILE).unlink()
    observer.step()
    assert len(calls) == 2
    assert observer.state.stage != bo.STAGE_COMPLETE


def test_automatic_sessions_wait_for_first_ready(tmp_path):
    observer, _, _, state_path, _, _, log = _auto_inputs(tmp_path)
    data = json.loads(state_path.read_text())
    for agent in data["agents"]:
        agent["state"] = "WAITING"
    state_path.write_text(json.dumps(data))
    observer.step()
    assert observer.state.stage == bo.STAGE_WAITING
    assert not log
    data["agents"][0]["state"] = "READY"
    state_path.write_text(json.dumps(data))
    observer.step()
    assert observer.state.stage == bo.STAGE_AWAITING_APPROVAL


@requires_sandbox
def test_observe_models_override_replaces_static_roster(tmp_path, monkeypatch):
    from tools.contest import cli

    monkeypatch.setenv("KILO_CONFIG_CONTENT", json.dumps({"provider": {
        name: {"options": {"baseURL": f"http://{name}/v1"}} for name in ("p", "q")
    }}))
    roster = _roster(tmp_path, enabled="true", agents=(("other", "other/model"),))
    observer, target, _, state, acceptance, private, log = _auto_inputs(tmp_path)
    monkeypatch.setattr(bo, "_observer_backend_factory",
                        lambda *a: (_backend_factory(log), lambda: None))
    monkeypatch.setattr(bo, "check_isolation", lambda *a: (True, ""))
    args = ["observe", "start", "--target", str(target), "--state", str(state),
            "--observer-dir", str(private), "--acceptance-map", str(acceptance),
            "--collect-dir", str(observer.inputs.collect_dir), "--models", "p/m,q/m2",
            "--roster", str(roster), "--max-steps", "1"]
    assert cli.main(args) == 2
    assert bo._read_state(private).stage == bo.STAGE_AWAITING_APPROVAL
    assert cli.main(["observe", "approve", "--state", str(private),
                     "--actor", "op|https://op.invalid|u", "--all"]) == 0
    assert cli.main(args) == 0


def test_real_collect_output_is_read_without_renaming(tmp_path):
    """The observer consumes the same files the actual collector publishes."""
    from tools.collect.cli import action_collect

    target, base = t.init_target(tmp_path)
    result = action_collect(target, llm_call=None)
    context = bo.collect_context(result.collect_dir, base, target=target)
    assert "calc.py" in context


def test_observer_checkpoints_each_author_before_next_session(tmp_path, monkeypatch):
    observer, *_, log = _auto_inputs(tmp_path)
    original = observer._author_pack

    def interrupt(route, context, current):
        if route.key == _routes()[1].key:
            raise KeyboardInterrupt
        return original(route, context, current)

    monkeypatch.setattr(observer, "_author_pack", interrupt)
    with pytest.raises(KeyboardInterrupt):
        observer.step()
    saved = bo._read_state(observer.state_dir)
    assert len(saved.packs) == 1
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    assert resumed.step().stage == bo.STAGE_AWAITING_APPROVAL
    assert len(resumed.state.packs) == 2
    assert sum(item[0] == "create" for item in log) == 4


def test_observer_resume_never_runs_partial_author_set(tmp_path, monkeypatch):
    observer, target, base, _, acceptance, _, log = _auto_inputs(tmp_path)
    observer.step()
    _approve(observer, target, base, acceptance)
    observer.state.packs.popitem()
    observer._save()
    before = len(log)
    calls = []
    monkeypatch.setattr(ic, "run_blackbox", lambda *a, **kw: calls.append(a))
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    resumed.step()
    assert not calls
    assert resumed.state.stage == bo.STAGE_NOT_RUN
    assert len(log) == before


def test_observer_resume_pins_contract_even_if_collect_selection_is_unchanged(tmp_path):
    observer, *_, log = _auto_inputs(tmp_path)
    assert observer.step().stage == bo.STAGE_AWAITING_APPROVAL
    before = len(log)
    observer.inputs.contract = "different return value"
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    assert resumed.step().stage == bo.STAGE_NOT_RUN
    assert len(log) == before


def test_observer_preflight_error_drops_previous_verdict(tmp_path):
    observer, *_ = _auto_inputs(tmp_path)
    observer.state.stage = bo.STAGE_COMPLETE
    observer.state.blackbox_status = [{"candidate": "c1", "status": "PASS"}]
    observer.state_reader = lambda: (_ for _ in ()).throw(ValueError("unreadable"))
    status = bo.redacted_status(observer.step())
    assert status["stage"] == bo.STAGE_NOT_RUN
    assert not status.get("blackbox_status")


def test_completed_handoff_never_logs_private_paths(tmp_path, caplog):
    import logging

    observer, *_, private, _ = _auto_inputs(tmp_path)
    digest = "d" * 64
    observer.state.packs = {"entry": {"path": str(private / "bundle"), "digest": digest}}
    results = private / "results" / digest
    results.mkdir(parents=True)
    (results / ic.REVIEW_REPORT_MD).write_text("Private results")
    with caplog.at_level(logging.INFO, logger=bo.__name__):
        observer._write_review_handoff()
    assert str(private) in (results / "review-handoff.md").read_text()
    assert str(private) not in caplog.text
    assert "Reviewer prompt:" not in caplog.text


@requires_sandbox
def test_failed_isolation_clears_stale_pass_on_resume(tmp_path, monkeypatch):
    observer, target, base, _, acceptance, _, _ = _auto_inputs(tmp_path)
    observer.step()
    _approve(observer, target, base, acceptance)
    observer.step()
    assert observer.state.stage == bo.STAGE_COMPLETE
    assert observer.state.blackbox_status
    broken = bo.RuntimeIsolation(lambda private, candidates: (False, "runtime refused"))
    observer.inputs.isolation = broken
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    resumed.step()
    assert resumed.state.stage == bo.STAGE_NOT_RUN
    assert not resumed.state.blackbox_status


def test_failed_isolation_clears_stale_pass_in_review_stage(tmp_path, monkeypatch):
    observer, target, base, _, acceptance, _, _ = _auto_inputs(tmp_path)
    observer.step()
    _approve(observer, target, base, acceptance)
    observer.state.stage = bo.STAGE_AWAITING_APPROVAL
    observer.state.blackbox_status = [{"candidate": "c1", "status": "PASS"}]
    observer.state.isolated = True
    observer._save()
    broken = bo.RuntimeIsolation(lambda private, candidates: (False, "runtime refused"))
    observer.inputs.isolation = broken
    resumed = bo.BlackBoxObserver(observer.inputs, event_source=[])
    resumed.step()
    assert resumed.state.stage == bo.STAGE_NOT_RUN
    assert not resumed.state.blackbox_status
