"""tests/test_contest_interface_check.py — WORKFLOW-2 core black-box pack.

Builds a real target repository (a buggy `add`, a committed `contest-target.json`
and a ticket), clone-only and linked-worktree candidates one commit above the
base, a pack whose probe exercises the candidate CLI through `CANDIDATE_ROOT`, a
review and a human approval, then runs the pack.  The tests cover the pack/result
schemas, the three baseline mappings, the state/profile/approval gates, clone-only
commits read from the candidate's own object store, dirty worktrees being
ignored, stale inputs refusing before the first probe, resume reuse, and the
draft/review path never executing generated code.
"""

from __future__ import annotations

import configparser
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.contest import interface_check as ic  # noqa: E402


def _sandbox_supported():
    try:
        from tools.contest.isolation import SandboxIsolationPolicy
        return SandboxIsolationPolicy.discover().runtime_supported()
    except Exception:  # noqa: BLE001
        return False


requires_sandbox = pytest.mark.skipif(
    not _sandbox_supported(), reason="requires a working bubblewrap runtime")


PROFILE = {
    "version": 1,
    "test_roots": ["tests"],
    "test_file_required": True,
    "cross_mode": "pytest",
    "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
    "selected_test_command": ["python3", "-m", "pytest", "{test_files}"],
}
PROFILE_TEXT = json.dumps(PROFILE, indent=2) + "\n"
TICKET_NAME = "0001-fix.md"
TICKET_TEXT = "# 0001 — fix add\n\n**Status:** open\n\nMake add return the sum.\n"

FIXED = "def add(a, b):\n    return a + b\n"
BROKEN = "def add(a, b):\n    return a * b\n"


def git(repo, *args, check=True):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def git_ok(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                         capture_output=True).returncode == 0


def blob_sha(repo, ref):
    return hashlib_sha256(subprocess.run(
        ["git", "-C", str(repo), "cat-file", "blob", ref],
        capture_output=True, check=True).stdout)


def hashlib_sha256(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def init_target(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    git(target, "init", "-b", "main")
    git(target, "config", "user.email", "test@example.com")
    git(target, "config", "user.name", "Test")
    (target / "epic-tasks").mkdir()
    (target / "epic-tasks" / TICKET_NAME).write_text(TICKET_TEXT)
    (target / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (target / "contest-target.json").write_text(PROFILE_TEXT)
    git(target, "add", "-A")
    git(target, "commit", "-m", "base")
    base = git(target, "rev-parse", "HEAD")
    return target, base


def profile_sha(target, base):
    return blob_sha(target, f"{base}:contest-target.json")


def ticket_blob(target, base, name=TICKET_NAME):
    return git(target, "rev-parse", f"{base}:epic-tasks/{name}")


def make_bundle(tmp, base, profile_sha_value, *, probe_body=None, checks=None,
                pack_id="pack", required=True):
    bundle = tmp / "bundle"
    (bundle / "probes").mkdir(parents=True)
    (bundle / "probes" / "check.py").write_text(
        probe_body or DEFAULT_PROBE)
    (bundle / "probes" / "README.md").write_text("# probe sources\n")
    checks = checks or [{"id": "behavior", "expectation": "add(2, 3) returns 5",
                        "acceptance_ids": ["A1"]}]
    pack = {
        "version": 1,
        "pack_id": pack_id,
        "required": required,
        "ticket_sha": ticket_blob(tmp_target[0], tmp_target[1]),
        "base_sha": base,
        "target_profile_sha256": profile_sha_value,
        "probes": [{
            "id": "cli",
            "argv": ["python3", "probes/check.py"],
            "timeout_sec": 20,
            "needs_port": False,
            "checks": checks,
        }],
    }
    (bundle / "pack.json").write_text(json.dumps(pack, indent=2))
    return bundle


# The bundle is built inside a test that knows the target; this holder keeps
# make_bundle's signature small without a global in the public API.
tmp_target: tuple[Path, str] | None = None


DEFAULT_PROBE = """\
import json
import os
import sys

root = os.environ["CANDIDATE_ROOT"]
sys.path.insert(0, root)
import calc

value = calc.add(2, 3)
ok = value == 5
result = {
    "version": 1,
    "probe_id": "cli",
    "checks": [{
        "id": "behavior",
        "status": "PASS" if ok else "FAIL",
        "detail": f"add(2, 3) = {value}",
    }],
}
with open(os.environ["RESULT_FILE"], "w", encoding="utf-8") as stream:
    json.dump(result, stream)
"""


def agent_entry(name, path, commit, kind, base, *, provider="p", model="m",
                state="READY"):
    return {
        "agent": {"name": name, "provider_id": provider, "model_id": model},
        "workspace": {"agent": name, "path": str(path),
                      "branch": f"contest/01/{name}", "base_sha": base,
                      "kind": kind},
        "state": state,
        "commit": commit,
        "deadline_commit": False,
    }


def make_state(tmp, target, base, agents, *, ticket=TICKET_NAME,
               profile_mode="PROFILE", profile_sha_value=None,
               target_path=None, drop_identity=False):
    data = {
        "round_no": 1,
        "ticket": ticket,
        "base_sha": base,
        "started_at": 0,
        "target_path": str(target) if target_path is None else target_path,
        "profile_path": "contest-target.json",
        "profile_sha256": (profile_sha_value if profile_sha_value is not None
                          else profile_sha(target, base)),
        "profile_mode": profile_mode,
        "agents": agents,
    }
    if drop_identity:
        for key in ("target_path", "profile_path", "profile_sha256", "profile_mode"):
            data.pop(key, None)
    path = tmp / "state.json"
    path.write_text(json.dumps(data, indent=2))
    return path


def clone_candidate(tmp, target, name, content):
    cand = tmp / name
    subprocess.run(["git", "clone", "-q", str(target), str(cand)], check=True)
    git(cand, "config", "user.email", "test@example.com")
    git(cand, "config", "user.name", "Test")
    (cand / "calc.py").write_text(content)
    git(cand, "add", "-A")
    git(cand, "commit", "-m", name)
    return cand, git(cand, "rev-parse", "HEAD")


def worktree_candidate(target, tmp, name, content, dirty=None):
    wt = tmp / name
    git(target, "worktree", "add", "-b", f"contest/01/{name}", str(wt),
        git(target, "rev-parse", "HEAD"))
    git(wt, "config", "user.email", "test@example.com")
    git(wt, "config", "user.name", "Test")
    (wt / "calc.py").write_text(content)
    git(wt, "add", "-A")
    git(wt, "commit", "-m", name)
    if dirty is not None:
        (wt / "calc.py").write_text(dirty)
    return wt, git(wt, "rev-parse", "HEAD")


def make_acceptance(tmp, mapping=None):
    path = tmp / "acceptance.json"
    path.write_text(json.dumps(mapping or {"A1": "add returns the sum"}))
    return path


def make_review(bundle, *, covered=("A1",), verdict="approve", reviewer=None,
                findings=()):
    reviewer = reviewer or ic.Identity("reviewer", "http://review", "m")
    reply = json.dumps({
        "verdict": verdict,
        "findings": list(findings),
        "covered_acceptance_ids": list(covered),
    })
    return ic.review_pack(bundle, lambda prompt: reply, ticket=TICKET_TEXT,
                        acceptance_ids=list(covered), reviewer=reviewer)


def make_approval(bundle, tmp, target, base, *, reviewer=None, entrants=None,
                  pins=None, author=None, approver=None, acceptance_map=None):
    reviewer = reviewer or ic.Identity("reviewer", "http://review", "m")
    author = author or ic.Identity("author", "http://author", "a")
    approver = approver or ic.Identity("human", "http://human", "h")
    entrants = entrants or [ic.Identity("p", "", "m")]
    pins = dict(pins or {})
    pins.setdefault("round_no", 1)
    pins.setdefault("target", str(target.resolve()))
    pins.setdefault("git_common_dir",
                    git(target, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    pins.setdefault("ticket_path", f"epic-tasks/{TICKET_NAME}")
    pins.setdefault("ticket_blob_sha256", ticket_blob(target, base))
    pins.setdefault("acceptance_map_sha256",
                    ic.load_acceptance_map(acceptance_map or make_acceptance(tmp))[1])
    pins.setdefault("base_sha", base)
    pins.setdefault("target_profile_sha256", profile_sha(target, base))
    return ic.approve_pack(bundle, approver, author=author, reviewer=reviewer,
                          entrants=entrants, pins=pins)


def prepared(tmp, name="run", *, candidate_content=FIXED, dirty=None,
             profile_mode="PROFILE", drop_identity=False, extra_agents=()):
    """A fully wired target/bundle/review/approval/state for one run."""
    target, base = init_target(tmp)
    global tmp_target
    tmp_target = (target, base)
    bundle = make_bundle(tmp, base, profile_sha(target, base))
    ticket_text = (target / "epic-tasks" / TICKET_NAME).read_text()
    make_review(bundle)
    acceptance = make_acceptance(tmp)
    approval = make_approval(bundle, tmp, target, base, acceptance_map=acceptance)
    if candidate_content is None:
        candidates = []
    else:
        cand, sha = clone_candidate(tmp, target, "c1", candidate_content)
        candidates = [agent_entry("c1", cand, sha, "clone", base)]
    for index, (path, commit, kind, content, dirty_content) in enumerate(extra_agents):
        if dirty_content is not None:
            (path / "calc.py").write_text(dirty_content)
        candidates.append(agent_entry(f"c{index + 2}", path, commit, kind, base))
    state = make_state(tmp, target, base, candidates,
                       profile_mode=profile_mode, drop_identity=drop_identity)
    return target, base, bundle, approval, state, acceptance


# ---------------------------------------------------------------------------
# Pack and result schemas
# ---------------------------------------------------------------------------

def test_pack_manifest_and_refusals(tmp_path):
    target, base = init_target(tmp_path)
    global tmp_target
    tmp_target = (target, base)
    bundle = make_bundle(tmp_path, base, profile_sha(target, base))
    first = ic.pack_content_hash(bundle)
    assert ic.load_pack(bundle).pack_id == "pack"
    # Sibling approvals/reviews/results never change the pack hash.
    (bundle / "approval.json").write_text("{}")
    (bundle / "review.json").write_text("{}")
    (bundle / "results").mkdir()
    (bundle / "results" / "x.json").write_text("{}")
    assert ic.pack_content_hash(bundle) == first
    # An undeclared root entry is refused.
    (bundle / "extra.txt").write_text("x")
    with pytest.raises(ic.PackError, match="undeclared bundle input"):
        ic.load_pack(bundle)
    (bundle / "extra.txt").unlink()
    # A symlink inside probes/ is refused.
    os.symlink("/etc/passwd", bundle / "probes" / "link")
    with pytest.raises(ic.PackError, match="symlink"):
        ic.load_pack(bundle)
    (bundle / "probes" / "link").unlink()
    # Duplicate JSON keys and nonfinite numbers are refused.
    raw = (bundle / "pack.json").read_text()
    (bundle / "pack.json").write_text(raw.replace('"version": 1', '"version": 1, "version": 1'))
    with pytest.raises(ic.PackError):
        ic.load_pack(bundle)
    (bundle / "pack.json").write_text(raw.replace('"timeout_sec": 20',
                                                  '"timeout_sec": NaN'))
    with pytest.raises(ic.PackError):
        ic.load_pack(bundle)
    pack = json.loads(raw)
    pack["probes"][0]["checks"][0]["extra"] = 1
    (bundle / "pack.json").write_text(json.dumps(pack))
    with pytest.raises(ic.PackError, match="unknown fields"):
        ic.load_pack(bundle)
    # An empty probe list and an empty check list are refusals.
    pack["probes"][0]["checks"] = []
    (bundle / "pack.json").write_text(json.dumps(pack))
    with pytest.raises(ic.PackError, match="nonempty checks"):
        ic.load_pack(bundle)
    pack["probes"] = []
    (bundle / "pack.json").write_text(json.dumps(pack))
    with pytest.raises(ic.PackError, match="nonempty probes"):
        ic.load_pack(bundle)
    # An argv input excluded from the manifest (results/) is undeclared.
    pack["probes"] = [{"id": "cli", "argv": ["python3", "results/x.json"],
                      "timeout_sec": 1, "needs_port": False,
                      "checks": [{"id": "c", "expectation": "e",
                                  "acceptance_ids": ["A1"]}]}]
    (bundle / "pack.json").write_text(json.dumps(pack))
    with pytest.raises(ic.PackError, match="undeclared input"):
        ic.load_pack(bundle)


def test_validate_result_rules():
    good = json.dumps({"version": 1, "probe_id": "p",
                       "checks": [{"id": "c", "status": "PASS",
                                   "detail": "ok"}]}).encode()
    validated = ic.validate_result(good, "p", ["c"])
    assert validated["checks"] == [{"id": "c", "status": "PASS", "detail": "ok"}]
    bad_cases = {
        "wrong probe": json.dumps({"version": 1, "probe_id": "q",
                                  "checks": [{"id": "c", "status": "PASS",
                                              "detail": ""}]}).encode(),
        "extra field": json.dumps({"version": 1, "probe_id": "p",
                                  "checks": [], "extra": 1}).encode(),
        "duplicate check": json.dumps({"version": 1, "probe_id": "p",
                                      "checks": [{"id": "c", "status": "PASS",
                                                  "detail": ""},
                                                 {"id": "c", "status": "FAIL",
                                                  "detail": ""}]}).encode(),
        "bad status": json.dumps({"version": 1, "probe_id": "p",
                                 "checks": [{"id": "c", "status": "SKIP",
                                             "detail": ""}]}).encode(),
        "non-string detail": json.dumps({"version": 1, "probe_id": "p",
                                        "checks": [{"id": "c", "status": "PASS",
                                                    "detail": 3}]}).encode(),
        "nonfinite": b'{"version":1,"probe_id":"p","checks":[{"id":"c","status":"PASS","detail":NaN}]}',
        "duplicate keys": b'{"version":1,"probe_id":"p","checks":[],"checks":[]}',
        "wrong version": b'{"version":2,"probe_id":"p","checks":[]}',
    }
    for name, raw in bad_cases.items():
        with pytest.raises(ic.ResultError):
            ic.validate_result(raw, "p", ["c"])
    with pytest.raises(ic.ResultError):
        ic.validate_result(good, "p", ["other"])


def test_compare_cells_mappings():
    def result(status, check="c"):
        return {"status": status, "checks": [{"id": check, "status": status,
                                            "detail": ""}]}

    assert ic.compare_results(result("PASS"), result("PASS"))["mappings"]["c"] == "unchanged pass"
    assert ic.compare_results(result("PASS"), result("FAIL"))["mappings"]["c"] == "regression"
    assert ic.compare_results(result("FAIL"), result("PASS"))["mappings"]["c"] == "improvement"
    assert ic.compare_results(result("FAIL"), result("FAIL"))["mappings"]["c"] == "baseline difference"
    blocked = ic.compare_results(result("ERROR"), result("PASS"))
    assert blocked["mappings"]["c"] == "blocked"
    assert blocked["status"] == "ERROR"
    not_run = ic.compare_results(result("NOT RUN"), result("PASS"))
    assert not_run["status"] == "ERROR"
    # A missing check never passes.
    merged = ic.compare_cells({"checks": [{"id": "a", "status": "PASS"}]},
                             {"checks": [{"id": "b", "status": "PASS"}]})
    assert merged["mappings"]["b"] == "blocked"


# ---------------------------------------------------------------------------
# End-to-end run, candidate kinds, resume
# ---------------------------------------------------------------------------

@requires_sandbox
def test_run_clone_only_candidate_and_resume(tmp_path):
    target, base, bundle, approval, state, acceptance = prepared(tmp_path)
    cand = tmp_path / "c1"
    sha = git(cand, "rev-parse", "HEAD")
    # The candidate's commit is not in the target: it is read from the clone.
    assert not git_ok(target, "cat-file", "-e", f"{sha}^{{commit}}")
    out = tmp_path / "out"
    summary = ic.run_blackbox(state, bundle, target=target, output=out)
    assert summary["status"] == "RUN"
    row = summary["comparison"]["candidates"][0]
    assert row["name"] == "c1"
    assert row["status"] == "PASS"
    assert row["improvements"] == 1
    assert row["regressions"] == 0
    records = {p.name: json.loads(p.read_text()) for p in (out / "results").glob("*.json")}
    base_record = next(r for r in records.values() if r["candidate"] == "base")
    cand_record = next(r for r in records.values() if r["candidate"] == "c1")
    assert base_record["status"] == "FAIL"
    assert cand_record["status"] == "PASS"
    assert cand_record["candidate_sha"] == sha
    assert cand_record["pack_content_hash"] == ic.pack_content_hash(bundle)
    assert cand_record["artifact_id"] == f"bb:pack:cli:c1:{sha}"
    assert cand_record["artifact_id"] + "#behavior" == \
        f"bb:pack:cli:c1:{sha}#behavior"
    # The target and the candidate source trees are untouched.
    assert git(target, "status", "--porcelain") == ""
    assert git(cand, "status", "--porcelain") == ""
    assert (target / "calc.py").read_text() == "def add(a, b):\n    return a - b\n"
    # Scratch copies are removed after the cell.
    assert not (out / "scratch").exists()
    # Resume reuses complete PASS/FAIL cells and rewrites nothing.
    before = {p: p.read_bytes() for p in (out / "results").glob("*.json")}
    again = ic.run_blackbox(state, bundle, target=target, output=out)
    assert again["status"] == "RUN"
    after = {p: p.read_bytes() for p in (out / "results").glob("*.json")}
    assert before == after


@requires_sandbox
def test_linked_worktree_dirty_ignored_and_nonready_skipped(tmp_path):
    target, base, bundle, approval, state, acceptance = prepared(tmp_path)
    wt, sha = worktree_candidate(target, tmp_path, "c2", FIXED, dirty=BROKEN)
    # The dirty checkout breaks the behavior; the commit is what must run.
    agents = [agent_entry("c2", wt, sha, "worktree", base),
              agent_entry("c3", wt, sha, "worktree", base, state="GAVE_UP")]
    # A second-commit READY candidate is diagnostic and refuses a real run.
    cand2, sha2 = clone_candidate(tmp_path, target, "c4", FIXED)
    git(cand2, "commit", "--allow-empty", "-m", "second")
    sha2 = git(cand2, "rev-parse", "HEAD")
    agents.append(agent_entry("c4", cand2, sha2, "clone", base))
    state = make_state(tmp_path, target, base, agents)
    eligible, skipped = ic.eligible_candidates(ic._resolve_state(state), target)
    assert [entry["name"] for entry in eligible] == ["c2"]
    reasons = {entry["name"]: entry["reason"] for entry in skipped}
    assert "not READY" in reasons["c3"]
    assert "2 commits" in reasons["c4"]
    with pytest.raises(ic.ApprovalError):
        ic.run_blackbox(state, bundle, target=target, output=tmp_path / "out_refuse")
    # A non-READY second-commit candidate stays diagnostic and the run proceeds.
    data = json.loads(Path(state).read_text())
    data["agents"][2]["state"] = "GAVE_UP"
    state2 = tmp_path / "state_two_commit.json"
    state2.write_text(json.dumps(data))
    out = tmp_path / "out"
    summary = ic.run_blackbox(state2, bundle, target=target, output=out)
    assert summary["status"] == "RUN"
    assert summary["eligible"] == ["c2"]
    row = next(c for c in summary["comparison"]["candidates"] if c["name"] == "c2")
    assert row["status"] == "PASS"
    assert row["improvements"] == 1
    # The dirty change is still in the worktree (the runner did not reset it).
    assert (wt / "calc.py").read_text() == BROKEN


def test_reject_stale_inputs_before_first_probe(tmp_path):
    target, base, bundle, approval, state, acceptance = prepared(tmp_path)
    good_out = tmp_path / "out_good"

    def assert_refused(mutator, label):
        out = tmp_path / f"out_{label}"
        with pytest.raises(ic.ApprovalError):
            mutator(out)
        assert not (out / "comparison.json").exists()
        assert not (out / "results").exists()

    # Changed pack (the approval pins the content hash).
    def stale_pack(out):
        bad = tmp_path / "bundle_bad"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(bundle, bad)
        (bad / "pack.json").write_text((bad / "pack.json").read_text() + "\n")
        ic.run_blackbox(state, bad, target=target, output=out)

    assert_refused(stale_pack, "pack")

    # Missing approval.
    def no_approval(out):
        bad = tmp_path / "bundle_noappr"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(bundle, bad)
        (bad / "approval.json").unlink()
        ic.run_blackbox(state, bad, target=target, output=out)

    assert_refused(no_approval, "noapproval")

    # Changed profile hash in the state.
    def bad_profile(out):
        data = json.loads(Path(state).read_text())
        data["profile_sha256"] = "0" * 64
        bad_state = tmp_path / "state_bad_profile.json"
        bad_state.write_text(json.dumps(data))
        ic.run_blackbox(bad_state, bundle, target=target, output=out)

    assert_refused(bad_profile, "profile")

    # Changed base (another commit in the target).
    def bad_base(out):
        git(target, "commit", "--allow-empty", "-m", "after-base")
        data = json.loads(Path(state).read_text())
        data["base_sha"] = git(target, "rev-parse", "HEAD")
        bad_state = tmp_path / "state_bad_base.json"
        bad_state.write_text(json.dumps(data))
        ic.run_blackbox(bad_state, bundle, target=target, output=out)

    assert_refused(bad_base, "base")

    # Wrong ticket name: the approval pins the first ticket's blob.
    def bad_ticket(out):
        (target / "epic-tasks" / "0002-other.md").write_text("# other\n")
        git(target, "add", "-A")
        git(target, "commit", "-m", "second ticket")
        data = json.loads(Path(state).read_text())
        data["ticket"] = "0002-other.md"
        bad_state = tmp_path / "state_bad_ticket.json"
        bad_state.write_text(json.dumps(data))
        ic.run_blackbox(bad_state, bundle, target=target, output=out)

    assert_refused(bad_ticket, "ticket")

    # Stale acceptance map digest.
    def stale_map(out):
        changed = tmp_path / "acceptance_changed.json"
        changed.write_text(json.dumps({"A1": "add returns the sum, differently"}))
        ic.run_blackbox(state, bundle, target=target, output=out,
                        acceptance_map=changed)

    assert_refused(stale_map, "map")

    # Legacy state with no recorded identity cannot authorize.
    def no_identity(out):
        data = json.loads(Path(state).read_text())
        for key in ("target_path", "profile_path", "profile_sha256", "profile_mode"):
            data.pop(key, None)
        bad_state = tmp_path / "state_no_identity.json"
        bad_state.write_text(json.dumps(data))
        ic.run_blackbox(bad_state, bundle, target=target, output=out)

    assert_refused(no_identity, "identity")

    # Changed entrant set (an extra READY agent) refuses before probing.
    def changed_entrants(out):
        data = json.loads(Path(state).read_text())
        extra = agent_entry("c9", tmp_path / "missing", data["agents"][0]["commit"],
                            "clone", data["base_sha"], provider="p2", model="m2")
        data["agents"].append(extra)
        bad_state = tmp_path / "state_bad_entrants.json"
        bad_state.write_text(json.dumps(data))
        ic.run_blackbox(bad_state, bundle, target=target, output=out)

    assert_refused(changed_entrants, "entrants")


def test_approval_distinction_and_empty_eligible_set(tmp_path):
    target, base, bundle, approval, state, acceptance = prepared(tmp_path)
    reviewer = ic.Identity("reviewer", "http://review", "m")
    # Self-review is refused.
    with pytest.raises(ic.IdentityError):
        ic.approve_pack(bundle, ic.Identity("human", "http://human", "h"),
                       author=reviewer, reviewer=reviewer,
                       entrants=[ic.Identity("p", "", "m")],
                       pins={"round_no": 1, "target": str(target.resolve()),
                             "git_common_dir": git(target, "rev-parse",
                                                   "--path-format=absolute", "--git-common-dir"),
                             "ticket_path": f"epic-tasks/{TICKET_NAME}",
                             "ticket_blob_sha256": ticket_blob(target, base),
                             "acceptance_map_sha256":
                                 ic.load_acceptance_map(make_acceptance(tmp_path))[1],
                             "base_sha": base,
                             "target_profile_sha256": profile_sha(target, base)})
    # Zero eligible candidates is an explicit NOT RUN, not an empty green run.
    data = json.loads(Path(state).read_text())
    data["agents"][0]["state"] = "GAVE_UP"
    no_ready = tmp_path / "state_no_ready.json"
    no_ready.write_text(json.dumps(data))
    out = tmp_path / "out_not_run"
    summary = ic.run_blackbox(no_ready, bundle, target=target, output=out)
    assert summary["status"] == "NOT RUN"
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["status"] == "NOT RUN"
    assert "no eligible candidate" in manifest["reason"]
    report = json.loads((out / ic.REVIEW_REPORT_JSON).read_text())
    assert report["status"] == "NOT RUN"
    assert "no eligible candidate" in report["reason"]


# ---------------------------------------------------------------------------
# Identity, draft/review (no execution), CLI wiring
# ---------------------------------------------------------------------------

def test_identity_normalization_and_profile_metadata():
    assert ic.Identity("Kilo", "HTTP://Host:8080/v1/", "M").key == \
        ic.Identity("kilo", "http://host:8080/v1", "m").key
    assert ic.Identity("kilo", "http://host:80", "m").key == \
        ic.Identity("kilo", "http://host", "m").key
    assert ic.Identity("kilo", "http://host:8080", "m").key != \
        ic.Identity("kilo", "http://host:8080", "n").key
    config = configparser.ConfigParser()
    config.read_string("""
[reviewer]
provider_id = kilo
base_url = http://review:1234/v1
api_key = secret
model = m
[contest]
blackbox_review_llm_profile = reviewer
""")
    identity = ic.reviewer_identity(config)
    assert identity.key == ("kilo", "http://review:1234/v1", "m")
    assert "secret" not in json.dumps(identity.to_dict())
    no_provider = configparser.ConfigParser()
    no_provider.read_string("""
[reviewer]
base_url = http://review:1234/v1
api_key = secret
model = m
""")
    with pytest.raises(ic.IdentityError, match="provider_id"):
        ic.resolve_profile_identity(no_provider, "reviewer")
    with pytest.raises(ic.IdentityError):
        ic.reviewer_identity(configparser.ConfigParser())


def test_draft_and_review_never_execute(tmp_path):
    marker = tmp_path / "pwned"
    reply = json.dumps({
        "pack_id": "draft-pack",
        "probes": [{
            "id": "p",
            "argv": ["python3", "-c",
                     f"open(r'{marker}', 'w').write('x')"],
            "timeout_sec": 5,
            "needs_port": False,
            "checks": [{"id": "c", "expectation": "public behavior",
                        "acceptance_ids": ["A1"]}],
        }],
        "sources": {},
    })
    draft = ic.draft_pack(TICKET_TEXT, ["A1"], "contract text",
                         {"mode": "PROFILE"}, lambda prompt: reply,
                         out=tmp_path / "draft")
    assert not marker.exists(), "drafting executed generated code"
    assert ic.load_pack(draft.bundle).pack_id == "draft-pack"
    # Reviewing also never executes, and a strict approve needs full coverage.
    reviewed = ic.review_pack(draft.bundle,
                             lambda prompt: json.dumps({
                                 "verdict": "approve", "findings": [],
                                 "covered_acceptance_ids": ["A1"]}),
                             ticket=TICKET_TEXT, acceptance_ids=["A1"],
                             reviewer=ic.Identity("reviewer", "http://r", "m"))
    assert reviewed.verdict == "approve"
    assert not marker.exists()
    incomplete = ic.review_pack(draft.bundle,
                              lambda prompt: json.dumps({
                                  "verdict": "approve", "findings": [],
                                  "covered_acceptance_ids": []}),
                              ticket=TICKET_TEXT, acceptance_ids=["A1"],
                              reviewer=ic.Identity("reviewer", "http://r", "m"))
    assert incomplete.verdict == "revise"
    broken = ic.review_pack(draft.bundle, lambda prompt: "not json",
                           reviewer=ic.Identity("reviewer", "http://r", "m"))
    assert broken.verdict == "revise"
    # An incomplete draft cannot be approved without complete pins.
    with pytest.raises(ic.ApprovalError):
        ic.approve_pack(draft.bundle, ic.Identity("human", "http://h", "h"),
                       author=ic.Identity("author", "http://a", "a"),
                       reviewer=reviewed.reviewer,
                       entrants=[ic.Identity("p", "", "m")],
                       require_complete=True)


def test_cli_review_requires_reviewer_identity(tmp_path):
    target, base, bundle, approval, state, acceptance = prepared(tmp_path)
    roster = tmp_path / "no-reviewer.ini"
    roster.write_text("[contest]\nbackend = kilo\ngate_llm_profile = gate\n"
                     "[gate]\nprovider_id = kilo\nbase_url = http://gate:1/v1\n"
                     "api_key = k\nmodel = m\n"
                     "[contest.agent.a]\nmodel = kilo/m\n")
    result = subprocess.run(
        [sys.executable, "-m", "tools.contest", "blackbox", "review",
         "--target", str(target), "--pack", str(bundle),
         "--ticket", str(target / "epic-tasks" / TICKET_NAME), "--base", base,
         "--acceptance-map", str(acceptance), "--roster", str(roster)],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert result.returncode == 1
    assert "reviewer identity is required" in result.stderr


@requires_sandbox
def test_cli_validate_and_run(tmp_path):
    target, base, bundle, approval, state, acceptance = prepared(tmp_path)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    base_run = [sys.executable, "-m", "tools.contest", "blackbox", "validate"]
    validate = subprocess.run(
        base_run + ["--target", str(target), "--pack", str(bundle),
                    "--ticket", str(target / "epic-tasks" / TICKET_NAME),
                    "--base", base, "--acceptance-map", str(acceptance), "--json"],
        capture_output=True, text=True, env=env, timeout=60)
    assert validate.returncode == 0, validate.stderr
    payload = json.loads(validate.stdout)
    assert payload["ok"] is True
    assert payload["approval"] == "present"
    # Missing approval refuses before the first probe.
    no_appr = tmp_path / "bundle_noappr"
    shutil.copytree(bundle, no_appr)
    (no_appr / "approval.json").unlink()
    run = subprocess.run(
        [sys.executable, "-m", "tools.contest", "blackbox", "run",
         "--target", str(target), "--pack", str(no_appr),
         "--state", str(state), "--out", str(tmp_path / "out_cli")],
        capture_output=True, text=True, env=env, timeout=60)
    assert run.returncode == 1
    assert "approval is missing" in run.stderr
    # The approved run succeeds and writes the Markdown comparison.
    ok = subprocess.run(
        [sys.executable, "-m", "tools.contest", "blackbox", "run",
         "--target", str(target), "--pack", str(bundle),
         "--state", str(state), "--out", str(tmp_path / "out_cli2")],
        capture_output=True, text=True, env=env, timeout=120)
    assert ok.returncode == 0, ok.stderr
    assert (tmp_path / "out_cli2" / "comparison.md").is_file()
    report_path = tmp_path / "out_cli2" / ic.REVIEW_REPORT_JSON
    assert report_path.is_file()
    report = json.loads(report_path.read_text())
    assert report["status"] == "PASS"
    assert report["ticket_blob_sha256"] == ic._expected_ticket_blob(
        ic._resolve_state(state), target)
    assert report["base_sha"] == base
    assert report["pack_digest"] == ic.pack_content_hash(bundle)
    assert report["candidates"][0]["sha"]
    assert report["candidates"][0]["models"]
    assert report["candidates"][0]["probes"][0]["checks"]
    assert (tmp_path / "out_cli2" / ic.REVIEW_REPORT_MD).is_file()
    # compare is read-only and starts no probes.
    before = {p: p.read_bytes() for p in (tmp_path / "out_cli2" / "results").glob("*.json")}
    comp = subprocess.run(
        [sys.executable, "-m", "tools.contest", "blackbox", "compare",
         "--target", str(target), "--pack", str(bundle),
         "--state", str(state), "--out", str(tmp_path / "out_cli2")],
        capture_output=True, text=True, env=env, timeout=60)
    assert comp.returncode == 0, comp.stderr
    after = {p: p.read_bytes() for p in (tmp_path / "out_cli2" / "results").glob("*.json")}
    assert before == after


def test_system_report_covers_failures_and_redacts_probe_output(tmp_path):
    pack = ic.BlackBoxPack(
        version=1, pack_id="report-pack", required=True, ticket_sha="a" * 40,
        base_sha="b" * 40, target_profile_sha256="c" * 64,
        probes=(ic.Probe(
            id="cli", argv=("python3", "probes/check.py"), timeout_sec=10,
            needs_port=False,
            checks=(ic.Check("behavior", "public command succeeds", ("A1",)),)),))
    reviewer = ic.Identity("reviewer", "https://review.invalid/v1", "review-model")
    review = ic.ReviewVerdict("approve", (), ("A1",), pack.pack_id, "d" * 64,
                              reviewer, "e" * 64)
    sha = "f" * 40
    artifact_id = f"bb:{pack.pack_id}:cli:candidate:{sha}"
    comparison = {
        "candidates": [{"name": "candidate", "commit": sha, "status": "FAIL"}],
        "rows": [{"artifact_id": artifact_id, "check_id": artifact_id + "#behavior",
                  "probe_id": "cli", "check": "behavior", "base": "PASS",
                  "candidate": "FAIL", "mapping": "regression"}],
    }
    cells = {artifact_id: {
        "status": "FAIL", "reason": "check failed",
        "checks": [{"id": "behavior", "status": "FAIL",
                    "detail": "got api_key=SECRET_VALUE"}],
        "stdout": "failure; token=SECRET_VALUE", "stderr": "",
    }}
    report = ic.build_blackbox_report({
        "round": 184, "ticket_path": "epic-tasks/184.md",
        "ticket_blob_sha256": "1" * 40, "base_sha": "b" * 40,
        "pack": {"id": pack.pack_id, "content_hash": "d" * 64},
        "candidates": [{"name": "candidate", "commit": sha}],
    }, pack, review, comparison, cells, status="RUN")
    out = tmp_path / "operator-report"
    ic.write_blackbox_report(out, report)
    markdown = (out / ic.REVIEW_REPORT_MD).read_text()
    assert report["status"] == "FAIL"
    assert report["candidates"][0]["sha"] == sha
    assert report["candidates"][0]["probes"][0]["checks"][0]["acceptance_ids"] == ["A1"]
    assert "SECRET_VALUE" not in markdown
    assert "[REDACTED]" in markdown


@requires_sandbox
def test_candidate_profile_edit_does_not_change_pin(tmp_path):
    target, base, bundle, approval, state, acceptance = prepared(tmp_path)
    cand, _unused = clone_candidate(tmp_path, target, "c1p", FIXED)
    (cand / "contest-target.json").write_text(
        json.dumps({**PROFILE, "test_roots": ["tests", "missing"]}, indent=2) + "\n")
    git(cand, "add", "-A")
    git(cand, "commit", "--amend", "-m", "fix and edit the profile")
    sha = git(cand, "rev-parse", "HEAD")
    data = json.loads(Path(state).read_text())
    data["agents"][0]["workspace"]["path"] = str(cand)
    data["agents"][0]["commit"] = sha
    state2 = tmp_path / "state_profile_edit.json"
    state2.write_text(json.dumps(data))
    out = tmp_path / "out"
    summary = ic.run_blackbox(state2, bundle, target=target, output=out)
    assert summary["status"] == "RUN"
    manifest = json.loads((out / "manifest.json").read_text())
    # The profile is read from the target at the base, never from the candidate.
    assert manifest["profile"]["sha256"] == profile_sha(target, base)
    assert manifest["profile"]["verified"] is True
    row = summary["comparison"]["candidates"][0]
    assert row["status"] == "PASS"
    assert row["improvements"] == 1


def test_ready_ineligible_entries_refuse_before_probe(tmp_path):
    target, base, bundle, approval, state, acceptance = prepared(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-b", "main")
    git(other, "config", "user.email", "test@example.com")
    git(other, "config", "user.name", "Test")
    (other / "x.txt").write_text("x")
    git(other, "add", "-A")
    git(other, "commit", "-m", "other")

    def refusal(mutator, label):
        data = json.loads(Path(state).read_text())
        mutator(data)
        bad = tmp_path / f"state_{label}.json"
        bad.write_text(json.dumps(data))
        out = tmp_path / f"out_{label}"
        with pytest.raises(ic.ApprovalError):
            ic.run_blackbox(bad, bundle, target=target, output=out)
        assert not (out / "comparison.json").exists()
        assert not (out / "results").exists()

    def wrong_origin(data):
        git(tmp_path / "c1", "remote", "set-url", "origin", str(other))

    def wrong_agent(data):
        data["agents"][0]["workspace"]["agent"] = "someone-else"

    def moved_head(data):
        (tmp_path / "c1" / "extra.txt").write_text("x")
        git(tmp_path / "c1", "add", "-A")
        git(tmp_path / "c1", "commit", "-m", "extra")

    def wrong_round(data):
        data["round_no"] = 2

    refusal(wrong_origin, "origin")
    refusal(wrong_agent, "agent")
    refusal(moved_head, "head")
    refusal(wrong_round, "round")
    # A different target tree refuses on the approval's canonical target pin.
    out = tmp_path / "out_target"
    with pytest.raises(ic.ApprovalError):
        ic.run_blackbox(state, bundle, target=other, output=out)
    assert not (out / "comparison.json").exists()


def test_identity_both_backends_and_fallback(tmp_path, monkeypatch):
    roster = tmp_path / "roster.ini"
    roster.write_text("""
[contest]
backend = openrouter
gate_llm_profile = gate
openrouter_llm_profile = agents
draft_llm_profile = drafter
blackbox_review_llm_profile = reviewer

[gate]
provider_id = kilo
base_url = http://gate:4000/v1
api_key = g
model = gate-model

[agents]
provider_id = openrouter
base_url = http://openrouter:8000/v1
api_key = o
model = a/m

[drafter]
provider_id = drafter-provider
base_url = http://draft:5000/v1/
api_key = d
model = d/m

[reviewer]
provider_id = reviewer-provider
base_url = http://review:6000/v1
api_key = r
model = r/m

[contest.agent.a]
model = openrouter/a/m
""")
    config = ic.load_roster(roster)
    assert ic.reviewer_identity(config).key == (
        "reviewer-provider", "http://review:6000/v1", "r/m")
    assert ic.author_identity(config).key == (
        "drafter-provider", "http://draft:5000/v1", "d/m")
    entrants = ic.entrants_from_config(config)
    assert ic.Identity("openrouter", "http://openrouter:8000/v1", "a/m").key in {
        entry.key for entry in entrants}
    # Without a draft profile the author falls back to the gate profile.
    fallback = tmp_path / "fallback.ini"
    fallback.write_text(roster.read_text().replace(
        "draft_llm_profile = drafter\n", ""))
    fallback_config = ic.load_roster(fallback)
    assert ic.author_identity(fallback_config).key == (
        "kilo", "http://gate:4000/v1", "gate-model")
    # Kilo routes come from the provider, independently of the gate.
    kilo = tmp_path / "kilo.ini"
    kilo.write_text(roster.read_text().replace("backend = openrouter",
                                              "backend = kilo"))
    kilo_config = ic.load_roster(kilo)
    monkeypatch.delenv("KILO_CONFIG_CONTENT", raising=False)
    with pytest.raises(ic.IdentityError, match="unknown Kilo endpoint"):
        ic.entrants_from_config(kilo_config)
    monkeypatch.setenv("KILO_CONFIG_CONTENT", json.dumps({
        "provider": {"openrouter": {"options": {"baseURL": "https://Entrants:443/v1/"}}}}))
    assert ic.entrants_from_config(kilo_config) == (
        ic.Identity("openrouter", "https://entrants/v1", "a/m"),)


def test_kilo_routes_use_host_config_when_environment_overlay_is_absent(tmp_path, monkeypatch):
    """The observer uses the same host Kilo JSONC endpoint config as Kilo."""
    roster = tmp_path / "kilo.ini"
    roster.write_text("""
[contest]
backend = kilo
[contest.agent.a]
model = openrouter/a/m
""")
    host = tmp_path / ".config" / "kilo"
    host.mkdir(parents=True)
    (host / "kilo.jsonc").write_text("""
{
  // This is the host endpoint Kilo already uses.
  "provider": {"openrouter": {"options": {"baseURL": "https://host.example/v1"}}},
}
""")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("KILO_CONFIG_CONTENT", raising=False)

    config = ic.load_roster(roster)
    assert ic.entrants_from_config(config) == (
        ic.Identity("openrouter", "https://host.example/v1", "a/m"),)

    # An explicit round overlay remains authoritative over the host file.
    monkeypatch.setenv("KILO_CONFIG_CONTENT", json.dumps({
        "provider": {"openrouter": {"options": {"baseURL": "https://overlay.example/v1"}}}}))
    assert ic.entrants_from_config(config) == (
        ic.Identity("openrouter", "https://overlay.example/v1", "a/m"),)


def test_empty_pack_is_not_run(tmp_path):
    target, base, bundle, approval, state, acceptance = prepared(tmp_path)
    empty = tmp_path / "empty"
    shutil.copytree(bundle, empty)
    pack = json.loads((empty / "pack.json").read_text())
    pack["probes"] = []
    (empty / "pack.json").write_text(json.dumps(pack))
    out = tmp_path / "out_empty"
    summary = ic.run_blackbox(state, empty, target=target, output=out)
    assert summary["status"] == "NOT RUN"
    manifest = json.loads((out / "manifest.json").read_text())
    assert "empty required pack" in manifest["reason"]


@requires_sandbox
def test_resume_reconciles_candidates_even_with_cached_baseline(tmp_path, monkeypatch):
    target, base, bundle, _, state, _ = prepared(tmp_path)
    out = tmp_path / "out"
    monkeypatch.setenv("CANDIDATE_SHA", "unrelated")
    first = ic.run_blackbox(state, bundle, target=target, output=out)
    path = next(p for p in (out / "results").glob("*.json")
                if json.loads(p.read_bytes())["candidate"] == "c1")
    original = json.loads(path.read_bytes())
    for corruption in ("missing", "malformed", "checks", "artifact", "status"):
        bad = json.loads(json.dumps(original))
        if corruption == "missing":
            path.unlink()
        else:
            if corruption == "malformed":
                bad = []
            elif corruption == "checks":
                bad["checks"][0]["status"] = "FAIL"
            elif corruption == "artifact":
                bad["artifact_id"] = "another candidate"
            else:
                bad["status"] = "FAIL"
            path.write_text(json.dumps(bad))
        again = ic.run_blackbox(state, bundle, target=target, output=out)
        assert again["comparison"] == first["comparison"]
        assert json.loads(path.read_bytes()) == original


@pytest.mark.parametrize("change", ["review", "missing", "common", "path", "entrant"])
def test_invalid_approval_chain_runs_no_probes(tmp_path, monkeypatch, change):
    target, base, bundle, _, state, _ = prepared(tmp_path)
    review = bundle / "review.json"
    approval = bundle / "approval.json"
    pins = json.loads(approval.read_bytes())
    if change == "review":
        data = json.loads(review.read_bytes())
        data["covered_acceptance_ids"] = []
        review.write_text(json.dumps(data))
    elif change == "missing":
        review.unlink()
    elif change == "common":
        pins["git_common_dir"] = str(tmp_path)
    elif change == "path":
        pins["ticket_path"] = "wrong.md"
    else:
        pins["reviewer"] = pins["entrants"][0]
    approval.write_text(json.dumps(pins))
    monkeypatch.setattr(ic, "run_probe", lambda *a, **k: pytest.fail("launched"))
    with pytest.raises(ic.PackError):
        ic.run_blackbox(state, bundle, target=target, output=tmp_path / "out")


@requires_sandbox
def test_probe_gets_pinned_sha_and_absolute_paths(tmp_path, monkeypatch):
    target, base, bundle, _, state, _ = prepared(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CANDIDATE_SHA", "wrong")
    source = bundle / "probes/check.py"
    source.write_text(DEFAULT_PROBE.replace('f"add(2, 3) = {value}"', 'os.environ["CANDIDATE_SHA"]'))
    make_review(bundle)
    make_approval(bundle, tmp_path, target, base)
    ic.run_blackbox(state, bundle, target=target, output="relative")
    cells = [json.loads(p.read_bytes()) for p in Path("relative/results").glob("*.json")]
    assert len(cells) == 2
    for cell in cells:
        assert cell["checks"][0]["detail"] == cell["candidate_sha"]
    assert ic._common_dir(target) == str((target / ".git").resolve())


@requires_sandbox
def test_review_and_approval_use_host_overlay_and_committed_ticket(tmp_path, monkeypatch):
    from tools.contest import draft

    target, base, bundle, _, state, acceptance = prepared(tmp_path)
    ticket = target / "epic-tasks" / TICKET_NAME
    ticket.write_text("uncommitted draft")
    roster = tmp_path / "host.ini"
    roster.write_text("""[contest]
backend = openrouter
gate_llm_profile = gate
openrouter_llm_profile = agents
blackbox_review_llm_profile = reviewer
[gate]
provider_id = gate
base_url = http://gate/v1
api_key = x
model = gate
[agents]
provider_id = p
base_url = http://agents/v1
api_key = x
model = m
[reviewer]
provider_id = r
base_url = http://review/v1
model = reviewer
[contest.agent.c1]
model = p/m
""")
    (tmp_path / "contest.local.ini").write_text("[reviewer]\napi_key = fixture-only\n")
    calls = []

    def fake(settings, system):
        def review(prompt):
            calls.append((settings.api_key, prompt))
            return json.dumps({"verdict": "approve", "findings": [],
                               "covered_acceptance_ids": ["A1"]})
        return review

    monkeypatch.setattr(draft, "llm_call_for", fake)
    args = ["--target", str(target), "--pack", str(bundle), "--roster", str(roster)]
    inputs = args + ["--ticket", str(ticket), "--base", base, "--acceptance-map", str(acceptance)]
    assert ic._blackbox_main(["blackbox", "review", *inputs]) == 0
    assert len(calls) == 1 and calls[0][0] == "fixture-only"
    assert TICKET_TEXT.strip() in calls[0][1] and "uncommitted draft" not in calls[0][1]
    approve = ["blackbox", "approve", *inputs, "--approver", "human|http://local|user"]
    assert ic._blackbox_main(approve) == 1
    approve += ["--digest", ic.pack_content_hash(bundle)]
    assert ic._blackbox_main(approve) == 0
    assert ic._blackbox_main(["blackbox", "run", *args, "--state", str(state)]) == 0
    acceptance.write_text(json.dumps({"A1": "changed wording"}))
    assert ic._blackbox_main(approve) == 1


def test_draft_accepts_loaded_profile_and_strict_review(tmp_path):
    target, base, bundle, _, _, acceptance = prepared(tmp_path)
    profile = ic.load_profile_for(target, base)
    ids, _ = ic.load_acceptance_map(acceptance)
    data = json.loads((bundle / "pack.json").read_bytes())
    data["sources"] = {"probes/check.py": DEFAULT_PROBE}
    proposal = ic.draft_pack(TICKET_TEXT.encode(), ids, "contract", profile,
                             lambda prompt: json.dumps(data), out=tmp_path / "proposal")
    for bad in ['{"verdict":"revise","verdict":"approve","findings":[],"covered_acceptance_ids":["A1"]}',
                '{"verdict":"approve","findings":[],"covered_acceptance_ids":["A1"]} extra']:
        result = ic.review_pack(proposal.bundle, lambda prompt: bad, ticket=TICKET_TEXT.encode(),
                                acceptance_ids=ids)
        assert result.verdict == "revise"


@requires_sandbox
def test_late_ready_and_read_only_comparison(tmp_path, monkeypatch):
    target, base, bundle, _, state, _ = prepared(tmp_path)
    out = tmp_path / "out"
    ic.run_blackbox(state, bundle, target=target, output=out)
    path, sha = clone_candidate(tmp_path, target, "c2", FIXED)
    data = json.loads(state.read_bytes())
    data["agents"].append(agent_entry("c2", path, sha, "clone", base))
    state.write_text(json.dumps(data))
    calls = []
    real = ic.run_probe

    def counted(*args, **kwargs):
        calls.append(kwargs["extra_env"]["CANDIDATE_SHA"])
        return real(*args, **kwargs)

    monkeypatch.setattr(ic, "run_probe", counted)
    compare = ["blackbox", "compare", "--target", str(target), "--state", str(state),
               "--out", str(out), "--pack", str(bundle)]
    assert ic._blackbox_main(compare) == 1
    summary = ic.run_blackbox(state, bundle, target=target, output=out)
    assert [row["status"] for row in summary["comparison"]["candidates"]] == ["PASS", "PASS"]
    assert ic._blackbox_main(compare) == 0
    assert calls == [sha]


@requires_sandbox
def test_malformed_probe_bytes_are_persisted_as_error(tmp_path):
    target, base, bundle, _, state, _ = prepared(tmp_path)
    (bundle / "probes/check.py").write_text(
        'import os\nopen(os.environ["RESULT_FILE"], "wb").write(bytes([255]))\n')
    make_review(bundle)
    make_approval(bundle, tmp_path, target, base)
    out = tmp_path / "out"
    ic.run_blackbox(state, bundle, target=target, output=out)
    cells = [json.loads(p.read_bytes()) for p in (out / "results").glob("*.json")]
    assert {c["candidate"]: c["status"] for c in cells} == {"base": "ERROR", "c1": "NOT RUN"}
