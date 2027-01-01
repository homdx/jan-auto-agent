"""tests/test_contest_blackbox_auto_start.py — WORKFLOW-6.

The direct `contest run` lifecycle arms the real blinded observer from the
host's `blackbox_observer_enabled` setting.  The tests drive the actual CLI and
Kilo client against FakeKiloServer with a separate host checkout and an external
target carrying a committed v1 contest-target.json, a ticket with an explicit
Acceptance section and a pinned Collect artifact.  Only Kilo's answers and the
boundary proof are faked; parsing, pinned Git/profile identities, workspaces,
state.json, observer scheduling and the approval hold remain real.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
for _p in (str(ROOT), str(TESTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _kilo_fake import FakeKiloServer  # noqa: E402
from test_contest_cli import _git, _write, work_ready  # noqa: E402
from test_contest_interface_check import DEFAULT_PROBE  # noqa: E402
from tools.contest import cli  # noqa: E402
from tools.contest import isolation  # noqa: E402
from tools.contest import blackbox_observer as bo  # noqa: E402
from tools.contest.kilo_client import KiloServer  # noqa: E402

pytestmark = pytest.mark.xdist_group(name="port_bound_http_servers")

TICKET = "01-first.md"
TICKET_TEXT = """# 01 — first

**Status:** open
**Severity:** MEDIUM
**File:** `pkg/thing.py`
**Symbol:** `thing`
**Round:** 1
**Size:** S
**Also touches:** `tests/test_thing.py` (new)

**Public behavior:** required

Make thing return the fixed value.

## Acceptance
- `add(2, 3)` returns 5
- A test ships with the change
"""

PROFILE = {
    "version": 1,
    "test_roots": ["tests"],
    "test_file_required": True,
    "cross_mode": "pytest",
    "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
    "selected_test_command": ["python3", "-m", "pytest", "{test_files}"],
}

THING_CHANGED = "def thing():\n    return 42\n"
TEST = "def test_thing():\n    assert 1 + 1 == 2\n"


def _host(tmp_path):
    host = tmp_path / "host"
    (host / "rounds").mkdir(parents=True)
    (host / "kilo").write_text("", encoding="utf-8")
    _write(host / "agents.ini", "[collect]\nenabled = true\nuse_in_auto = true\n"
                                "dir = .collect\n\n[auto]\ntask_mode = code\n")
    return host


def _roster(host, *, enabled="true", models=("agent-a", "agent-b"),
            same_model=False):
    blocks = "".join(
        f"\n[contest.agent.{name}]\nmodel = kenary/"
        + ("agent-a:free" if same_model else f"{name}:free") + "\n"
        for name in models
    )
    text = f"""[contest]
kilo_bin = {host / 'kilo'}
server = spawn
backend = kilo
max_parallel = 2
max_rework = 1
turn_timeout_sec = 60
idle_event_timeout_sec = 900
max_questions_per_turn = 3
tmp_roots = /nowhere/*
out_dir = contest-out
rounds_dir = {host / 'rounds'}
variant = default
blackbox_observer_enabled = {enabled}
{blocks}"""
    path = host / "contest.ini"
    path.write_text(text, encoding="utf-8")
    return path


def _target(tmp_path, *, profile=True, collect="fresh"):
    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q", "-b", "main")
    _git(target, "config", "user.email", "test@example.invalid")
    _git(target, "config", "user.name", "test")
    _write(target / "scripts" / "next_task.py", "#!/usr/bin/env python3\n")
    _write(target / "scripts" / "append_task.py", "#!/usr/bin/env python3\n")
    _write(target / "pkg" / "__init__.py", "")
    _write(target / "pkg" / "thing.py", "def thing():\n    return 1\n")
    _write(target / "tests" / "test_base.py", "def test_base():\n    assert True\n")
    _write(target / "epic-tasks" / TICKET, TICKET_TEXT)
    _write(target / ".gitignore", "contest-out/\nruns/\n__pycache__/\n.collect/\n")
    if profile:
        _write(target / "contest-target.json", json.dumps(PROFILE, indent=2) + "\n")
    _git(target, "add", "-A")
    _git(target, "commit", "-q", "-m", "base")
    base = _git(target, "rev-parse", "HEAD")
    if collect:
        collect_dir = target / ".collect"
        collect_dir.mkdir()
        manifest = {
            "collector_version": "2", "generated_at": "2026-01-01T00:00:00Z",
            "git_sha": base if collect == "fresh" else "0" * 40,
            "dirty": False, "file_hashes": {},
        }
        artifact = {
            "modules": [{"path": "pkg/thing.py", "public_symbols": [{"name": "thing"}],
                         "imports": [], "language": "python"}],
            "test_map": {"pkg/thing.py": ["tests/test_base.py"]},
            "risk_index": [],
        }
        _write(collect_dir / "collect_manifest.json", json.dumps(manifest))
        _write(collect_dir / "artifact.json", json.dumps(artifact))
    return target, base


def _isolation_ok(monkeypatch):
    proof = isolation.IsolationProof(
        ok=True, reason="ok", runtime="bwrap", private_denied=True,
        candidate_workspace_readable=True, symlink_escape_denied=True,
        private_list_denied=True, private_stat_denied=True,
        private_open_denied=True, private_read_denied=True,
        parent_traversal_denied=True, proc_exposure_denied=True)
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "runtime_supported",
                        lambda self: True)
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "prove_candidate_denied",
                        lambda self, private, candidates, **kw: proof)


def _author_reply():
    return json.dumps({
        "pack_id": "obs",
        "probes": [{
            "id": "cli",
            "argv": ["python3", "probes/check.py"],
            "timeout_sec": 20,
            "needs_port": False,
            "checks": [
                {"id": "behavior", "expectation": "add(2, 3) == 5",
                 "acceptance_ids": ["acceptance:01"]},
                {"id": "test", "expectation": "a regression test passes",
                 "acceptance_ids": ["acceptance:02"]},
            ],
        }],
        "sources": {"probes/check.py": DEFAULT_PROBE},
    })


def _reviewer_reply():
    return json.dumps({"verdict": "approve", "findings": [],
                       "covered_acceptance_ids": ["acceptance:01", "acceptance:02"]})


class _Probe:
    """Records observer prompts and the exact contest state at author start."""

    def __init__(self, out_dir):
        self.out_dir = out_dir
        self.prompts = []
        self.states_at_author = []
        self.author_seen = threading.Event()
        self.agent_b_hold = threading.Event()
        self.lock = threading.Lock()

    def observer_reply(self, directory, text):
        if "Author one version-1 black-box pack" not in text and \
                "Review this black-box pack" not in text:
            return False
        with self.lock:
            self.prompts.append(text)
            if "Author one version-1 black-box pack" in text:
                try:
                    state = json.loads((self.out_dir / "state.json").read_text())
                    self.states_at_author.append(
                        {run["agent"]["name"]: run["state"] for run in state["agents"]})
                except Exception:
                    self.states_at_author.append({})
                self.author_seen.set()
                self.agent_b_hold.set()
        reply = _author_reply() if "Author one version-1 black-box pack" in text \
            else _reviewer_reply()
        Path(directory).mkdir(parents=True, exist_ok=True)
        (Path(directory) / "reply.json").write_text(reply, encoding="utf-8")
        return True

    def contestant(self, directory, text):
        if self.observer_reply(directory, text):
            return
        work_ready(directory, text)


def _scenario(probe, *, agent_b_ready=True, agent_b_delay=None):
    def turn_a(directory, text):
        probe.contestant(directory, text)

    def turn_b(directory, text):
        probe.contestant(directory, text)

    turns_b = {"on_prompt": turn_b, "events": ["busy", "idle"]}
    if agent_b_ready:
        turns_b = {"on_prompt": turn_b, "events": ["busy"],
                   "hold": probe.agent_b_hold}
    else:
        turns_b = {"on_prompt": lambda d, t: None, "events": ["busy", "idle"]}
    return {
        "turns": [{"on_prompt": probe.observer_reply, "events": ["busy", "idle"]}],
        "turns_by_name": {
            "01-agent-a": {"on_prompt": turn_a, "events": ["busy", "idle"]},
            "01-agent-b": turns_b,
        },
    }


def _setup_env(monkeypatch, tmp_path, host, fake):
    monkeypatch.chdir(host)
    monkeypatch.setenv("CONTEST_HOST_ROOT", str(host))
    monkeypatch.setenv("CONTEST_GATE_API_KEY", "unset-for-the-test")
    monkeypatch.delenv("KILO_CONFIG_CONTENT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    xdg = tmp_path / "xdg"
    _write(xdg / "kilo" / "kilo.jsonc", json.dumps({"provider": {
        "kenary": {"options": {"baseURL": fake.url + "/v1", "apiKey": "k"}}}}))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))


def _spawn(monkeypatch, holder):
    def spawn_server(binary, *, log_path, **kwargs):
        return KiloServer.attach(holder[-1].url)
    monkeypatch.setattr(cli.KiloServer, "spawn", staticmethod(spawn_server))


def _sessions(fake):
    return [r for r in fake.calls("POST") if r["path"] == "/session"]


def _prompt_texts(fake):
    out = []
    for record in fake.calls("POST"):
        if record["path"].endswith("/prompt_async"):
            text = "".join(p.get("text", "") for p in (record["body"] or {}).get("parts", []))
            out.append(text)
    return out


def _run(tmp_path, monkeypatch, *, enabled="true", profile=True, collect="fresh",
         models=("agent-a", "agent-b"), extra=(), agent_b_ready=True,
         observer_dir=None, explicit_root=True, scenario_hook=None, same_model=False,
         hold_timeout=3.0, real_isolation=False):
    host = _host(tmp_path)
    roster = _roster(host, enabled=enabled, models=models, same_model=same_model)
    target, base = _target(tmp_path, profile=profile, collect=collect)
    out = target / "contest-out" / "01"
    private = Path(observer_dir) if observer_dir else tmp_path / "private-observer"
    probe = _Probe(out)
    scenario = _scenario(probe, agent_b_ready=agent_b_ready)
    if scenario_hook:
        scenario_hook(scenario, probe)
    if not real_isolation:
        _isolation_ok(monkeypatch)
    holder = []
    _spawn(monkeypatch, holder)
    with FakeKiloServer(scenario) as fake:
        _setup_env(monkeypatch, tmp_path, host, fake)
        if not explicit_root and observer_dir is None:
            private = bo.default_observer_dir(
                SimpleNamespace(round_no=1, leg=None, base_sha=base), target).resolve()
        holder.append(fake)
        argv = ["run", "--ticket", "1", "--target", str(target),
                "--roster", str(roster), "--no-gate", "--no-tests", *extra]
        if explicit_root:
            argv += ["--observer-dir", str(private)]
        # Keep the sibling WAITING only long enough for the observer to start;
        # a variant that must not author still finishes promptly.
        timer = threading.Timer(hold_timeout, probe.agent_b_hold.set)
        timer.start()
        try:
            code = cli.main(argv)
        finally:
            timer.cancel()
            probe.agent_b_hold.set()
        return code, fake, probe, target, base, out, private


def test_direct_observer_never_falls_back_to_unpinned_ticket(
        tmp_path, monkeypatch):
    target, base = _target(tmp_path)
    private = tmp_path / "private-observer"
    dirty_ticket = tmp_path / "prepared-ticket.md"
    dirty_ticket.write_text(
        "# Wrong unpinned ticket\n\n**Acceptance:**\n- wrong: must not be used\n",
        encoding="utf-8")

    def unavailable(*_args, **_kwargs):
        raise OSError("pinned blob unavailable")

    monkeypatch.setattr(cli, "pinned_bytes", unavailable)
    with pytest.raises(ValueError, match="ticket bytes at the pinned base"):
        cli._direct_observer_prepare(
            private, target, base, f"epic-tasks/{TICKET}", dirty_ticket)
    assert not (private / "acceptance.json").exists()
    assert not (private / "contract.txt").exists()


def test_direct_run_starts_observer_at_first_ready_and_pins_identity(
        tmp_path, monkeypatch, capsys):
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, hold_timeout=20.0)
    assert code == 0, capsys.readouterr().err
    state = bo._read_state(private)
    assert state is not None
    assert state.stage == bo.STAGE_AWAITING_APPROVAL, (state.reason, fake.turn_errors)
    # The author started while one candidate was READY and the next WAITING.
    assert probe.states_at_author, "observer never authored at the first READY"
    assert any(row.get("agent-a") == "READY" and row.get("agent-b") == "WAITING"
               for row in probe.states_at_author), probe.states_at_author
    # Both fake candidates eventually reached READY.
    round_state = json.loads((out / "state.json").read_text())
    assert {r["agent"]["name"]: r["state"] for r in round_state["agents"]} == {
        "agent-a": "READY", "agent-b": "READY"}
    # Pinned target/profile/ticket/Collect/contract/routes.
    profile_sha = hashlib.sha256((target / "contest-target.json").read_bytes()).hexdigest()
    ticket_blob = _git(target, "rev-parse", f"{base}:epic-tasks/{TICKET}")
    assert state.base_sha == base
    assert state.profile_sha256 == profile_sha
    assert state.ticket_blob_sha256 == ticket_blob
    assert state.collect_sha256 and state.contract_sha256 and state.routes_digest
    assert state.entrant_identities
    assert len(state.packs) == 2
    for entry in state.packs.values():
        pack = json.loads((Path(entry["path"]) / "pack.json").read_text())
        assert pack["target_profile_sha256"] == profile_sha
        assert pack["base_sha"] == base
        assert pack["ticket_sha"] == ticket_blob
    # Prompts are blinded: no candidate name, code, diff, log, test output or outcome.
    joined = "\n".join(probe.prompts)
    assert "Author one version-1 black-box pack" in joined
    assert "Review this black-box pack" in joined
    for forbidden in ("agent-a", "agent-b", "return 42", "GAVE_UP",
                      "agent-a.patch", "runs/agent-a"):
        assert forbidden not in joined, forbidden
    # Approval commands are operator-facing and digest-bound.
    err = capsys.readouterr().err
    assert "observe status" in err and "observe approve" in err
    for entry in state.packs.values():
        assert entry["digest"] in err
        report = private / "results" / entry["digest"] / "review-report.json"
        assert {candidate["name"] for candidate in json.loads(report.read_text())["candidates"]} == {
            "agent-a", "agent-b"}
    # No probe ran before approval.
    assert not state.blackbox_status
    approvals = [line.split("python3 -m tools.contest ", 1)[1]
                 for line in err.splitlines() if line.startswith("black-box: observe approve:")]
    assert len(approvals) == len(state.packs)
    for command in approvals:
        assert cli.main(shlex.split(command.replace("OPERATOR", "fixture"))) == 0


def test_direct_run_disabled_makes_zero_observer_calls(tmp_path, monkeypatch, capsys):
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, enabled="false")
    assert code == 0
    assert probe.prompts == []
    assert not (private / bo.OBSERVER_STATE_FILE).exists()
    assert not any("Author one version-1 black-box pack" in text
                   for text in _prompt_texts(fake))


def test_direct_run_legacy_defaults_skips_with_exact_message(
        tmp_path, monkeypatch, capsys):
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, profile=False)
    assert code == 0
    assert ("black-box: NOT RUN — target uses LEGACY_DEFAULTS; add a valid "
            "contest-target.json to enable observer mode") in capsys.readouterr().err
    assert probe.prompts == []
    assert not (private / bo.OBSERVER_STATE_FILE).exists()


def test_direct_run_dry_run_reports_preflight_and_starts_nothing(
        tmp_path, monkeypatch, capsys):
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, extra=("--dry-run",))
    assert code == 0
    err = capsys.readouterr().err
    assert "black-box: isolation preflight PASS" in err
    assert _sessions(fake) == []
    assert not (private / bo.OBSERVER_STATE_FILE).exists()
    assert not out.exists()


def test_direct_run_one_family_records_not_run_before_authors(
        tmp_path, monkeypatch, capsys):
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, same_model=True)
    # Same model id for both slots -> one route/family.
    assert code == 0
    state = bo._read_state(private)
    assert state is not None
    assert state.stage == bo.STAGE_NOT_RUN
    assert "at least two distinct model families" in state.reason
    assert not any("Author one version-1 black-box pack" in text
                   for text in _prompt_texts(fake))


def test_direct_run_missing_collect_records_not_run_before_authors(
        tmp_path, monkeypatch, capsys):
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, collect=None)
    assert code == 0
    state = bo._read_state(private)
    assert state is not None
    assert state.stage == bo.STAGE_NOT_RUN
    assert not any("Author one version-1 black-box pack" in text
                   for text in _prompt_texts(fake))


def test_direct_run_resume_does_not_duplicate_observer_sessions(
        tmp_path, monkeypatch, capsys):
    first = _run(tmp_path, monkeypatch)
    code, fake, probe, target, base, out, private = first
    assert code == 0
    state = bo._read_state(private)
    assert state.stage == bo.STAGE_AWAITING_APPROVAL
    digests = {k: v["digest"] for k, v in state.packs.items()}
    before = len([r for r in _sessions(fake)])

    host = tmp_path / "host"
    _isolation_ok(monkeypatch)
    holder = []
    _spawn(monkeypatch, holder)
    with FakeKiloServer({"turns": []}) as fake2:
        _setup_env(monkeypatch, tmp_path, host, fake2)
        # Resume must see the same pinned contestant endpoints as the first run.
        _write(tmp_path / "xdg" / "kilo" / "kilo.jsonc", json.dumps({"provider": {
            "kenary": {"options": {"baseURL": fake.url + "/v1", "apiKey": "k"}}}}))
        holder.append(fake2)
        argv = ["run", "--ticket", "1", "--target", str(target),
                "--roster", str(host / "contest.ini"), "--no-gate", "--no-tests",
                "--observer-dir", str(private), "--resume"]
        code2 = cli.main(argv)
        assert code2 == 0, capsys.readouterr().err
        assert _sessions(fake2) == []
    resumed = bo._read_state(private)
    assert resumed.stage == bo.STAGE_AWAITING_APPROVAL
    assert {k: v["digest"] for k, v in resumed.packs.items()} == digests


def test_direct_new_private_dir_before_real_proof(tmp_path, monkeypatch, capsys):
    """First use must work with the same boundary check as a live entrant."""
    if not isolation.SandboxIsolationPolicy.discover().runtime_supported():
        pytest.skip("requires a working bubblewrap runtime")
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, real_isolation=True)
    assert code == 0, capsys.readouterr().err
    assert bo._read_state(private).stage == bo.STAGE_AWAITING_APPROVAL


def test_direct_no_ready_never_joins_idle_worker(tmp_path, monkeypatch, capsys):
    """A failed harvest has no observer work to wait for."""
    waits = []
    original = threading.Thread.join

    def bounded_join(thread, timeout=None):
        if thread.name == "direct-blackbox-observer":
            waits.append(timeout)
            timeout = 0.1
        return original(thread, timeout)

    def no_commits(scenario, probe):
        for turn in scenario["turns_by_name"].values():
            turn["on_prompt"] = lambda d, t: None

    monkeypatch.setattr(threading.Thread, "join", bounded_join)
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, agent_b_ready=False, scenario_hook=no_commits)
    assert (out / "state.json").exists(), capsys.readouterr().err
    assert not waits
    assert not probe.prompts


def test_direct_relay_reads_first_ready_leg(tmp_path, monkeypatch, capsys):
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, extra=("--legs", "2"))
    assert code == 0, capsys.readouterr().err
    assert not (out / "state.json").exists()
    state = bo._read_state(private)
    assert state and state.leg == 1, capsys.readouterr().err
    assert state.stage == bo.STAGE_AWAITING_APPROVAL


def test_direct_refuses_conflicting_private_roots(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CONTEST_ISOLATION_PRIVATE_DIR", str(tmp_path / "other"))
    code, fake, probe, target, base, out, private = _run(tmp_path, monkeypatch)
    assert code != 0
    assert "private directories differ" in capsys.readouterr().err
    assert not private.exists()
    assert not _sessions(fake)


def test_direct_default_root_dry_run_succeeds_and_leaves_nothing(
        tmp_path, monkeypatch, capsys):
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, explicit_root=False, extra=("--dry-run",))
    assert code == 0, capsys.readouterr().err
    err = capsys.readouterr().err
    assert "black-box: isolation preflight PASS" in err
    assert private == bo.default_observer_dir(
        SimpleNamespace(round_no=1, leg=None, base_sha=base), target).resolve()
    assert not private.exists()
    assert not out.exists()
    assert _sessions(fake) == []


def test_direct_enabled_profile_unavailable_runtime_refuses_dry_run(
        tmp_path, monkeypatch, capsys):
    broken = isolation.SandboxIsolationPolicy()
    broken._bwrap = None
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "discover",
                        classmethod(lambda cls: broken))
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, real_isolation=True, extra=("--dry-run",))
    assert code != 0
    err = capsys.readouterr().err
    assert "bubblewrap" in err or "isolation" in err
    assert not private.exists()
    assert not out.exists()
    assert _sessions(fake) == []


def test_direct_enabled_profile_unavailable_runtime_live_refuses(
        tmp_path, monkeypatch, capsys):
    broken = isolation.SandboxIsolationPolicy()
    broken._bwrap = None
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "discover",
                        classmethod(lambda cls: broken))
    code, fake, probe, target, base, out, private = _run(
        tmp_path, monkeypatch, real_isolation=True)
    assert code != 0
    err = capsys.readouterr().err
    assert "bubblewrap" in err or "isolation" in err
    assert private.is_dir()
    assert private.stat().st_mode & 0o777 == 0o700
    assert not out.exists()
    assert _sessions(fake) == []


@pytest.mark.skipif(not os.environ.get("CONTEST_LIVE_KILO_SMOKE"),
                    reason="opt-in live Kilo smoke; set CONTEST_LIVE_KILO_SMOKE=1")
def test_opt_in_live_kilo_smoke(tmp_path, monkeypatch):
    """Live recipe: real kilo serve in the measured prefix, no credentials."""
    from tools.contest.kilo_client import KiloServer, find_kilo_binary

    policy = isolation.SandboxIsolationPolicy.discover()
    if not policy.runtime_supported():
        pytest.fail("live Kilo smoke needs a working bubblewrap runtime")
    try:
        binary = find_kilo_binary(os.environ.get("KILO_BIN") or None)
    except Exception as exc:  # noqa: BLE001 — opt-in recipe reports the prerequisite
        pytest.fail(f"live Kilo smoke needs a local kilo binary: {exc}")
    private = tmp_path / "private-observer"
    private.mkdir()
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    (workspace / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "KILO_CONFIG_CONTENT": json.dumps({"provider": {}}),
        "CONTEST_ISOLATION_SANDBOX": json.dumps({
            "private": str(private),
            "workspaces": [str(workspace)],
            "base_dir": str(out),
        }),
    }
    server = KiloServer.spawn(binary, log_path=str(out / "kilo-serve.log"),
                              health_timeout=60.0, env=env)
    try:
        assert server.base_url.startswith("http://")
    finally:
        server.close()
