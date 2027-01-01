"""tests/test_contest_interface_check_http.py — WORKFLOW-2 HTTP probes.

A fixture pack drives a local HTTP probe against the base and two candidates
with different internals.  The probe receives a loopback ``PORT``, starts the
candidate's own server, checks the public ``/value`` response and that the probe
environment does not carry inherited secrets/proxy variables, and writes one
result object.  The tests also cover the bind-race infrastructure error, the
process-group timeout kill, and missing/invalid result files.

Every test that hands a port to another process carries the required xdist
group marker (pytest.ini runs with ``--dist=loadgroup``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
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


pytestmark = [
    pytest.mark.xdist_group(name="port_bound_http_servers"),
    pytest.mark.skipif(not _sandbox_supported(),
                       reason="requires a working bubblewrap runtime"),
]

PROFILE = {
    "version": 1,
    "test_roots": ["tests"],
    "cross_mode": "pytest",
    "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
    "selected_test_command": ["python3", "-m", "pytest", "{test_files}"],
}
TICKET_NAME = "0001-http.md"
TICKET_TEXT = "# 0001 — serve the value\n\n**Status:** open\n"

SERVER = '''\
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

VALUE = {value!r}

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/value":
            body = json.dumps({{"value": VALUE}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass

HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
'''

PROBE = '''\
import json
import os
import subprocess
import sys
import time
import urllib.request

root = os.environ["CANDIDATE_ROOT"]
port = os.environ["PORT"]
leaks = [name for name in ("API_KEY", "HTTPS_PROXY", "http_proxy", "ALL_PROXY")
         if name in os.environ]
proc = subprocess.Popen([sys.executable, os.path.join(root, "server.py")],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    body = None
    for _ in range(120):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/value", timeout=1) as r:
                body = json.loads(r.read())["value"]
            break
        except Exception:
            time.sleep(0.05)
    checks = [
        {"id": "http", "status": "PASS" if body == "5" else "FAIL",
         "detail": f"GET /value -> {body!r}"},
        {"id": "no_secrets", "status": "PASS" if not leaks else "FAIL",
         "detail": f"inherited secrets/proxies: {leaks}"},
    ]
    with open(os.environ["RESULT_FILE"], "w", encoding="utf-8") as stream:
        json.dump({"version": 1, "probe_id": "http", "checks": checks}, stream)
finally:
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
'''


def git(repo, *args, check=True):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def blob_sha(repo, ref):
    import hashlib
    return hashlib.sha256(subprocess.run(
        ["git", "-C", str(repo), "cat-file", "blob", ref],
        capture_output=True, check=True).stdout).hexdigest()


def build_target(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    git(target, "init", "-b", "main")
    git(target, "config", "user.email", "test@example.com")
    git(target, "config", "user.name", "Test")
    (target / "epic-tasks").mkdir()
    (target / "epic-tasks" / TICKET_NAME).write_text(TICKET_TEXT)
    (target / "server.py").write_text(SERVER.format(value="1"))
    (target / "contest-target.json").write_text(json.dumps(PROFILE, indent=2) + "\n")
    git(target, "add", "-A")
    git(target, "commit", "-m", "base")
    base = git(target, "rev-parse", "HEAD")
    return target, base


def make_bundle(tmp, base, target):
    bundle = tmp / "bundle"
    (bundle / "probes").mkdir(parents=True)
    (bundle / "probes" / "http_check.py").write_text(PROBE)
    (bundle / "probes" / "README.md").write_text("# http probe\n")
    pack = {
        "version": 1,
        "pack_id": "http-pack",
        "required": True,
        "ticket_sha": git(target, "rev-parse", f"{base}:epic-tasks/{TICKET_NAME}"),
        "base_sha": base,
        "target_profile_sha256": blob_sha(target, f"{base}:contest-target.json"),
        "probes": [{
            "id": "http",
            "argv": ["python3", "probes/http_check.py"],
            "timeout_sec": 20,
            "needs_port": True,
            "checks": [
                {"id": "http", "expectation": "GET /value returns 5",
                 "acceptance_ids": ["A1"]},
                {"id": "no_secrets", "expectation": "the probe does not inherit secrets or proxies",
                 "acceptance_ids": ["A2"]},
            ],
        }],
    }
    (bundle / "pack.json").write_text(json.dumps(pack, indent=2))
    return bundle


def make_candidate(target, tmp_path, name, value):
    cand = tmp_path / name
    subprocess.run(["git", "clone", "-q", str(target), str(cand)], check=True)
    git(cand, "config", "user.email", "test@example.com")
    git(cand, "config", "user.name", "Test")
    (cand / "server.py").write_text(SERVER.format(value=value))
    git(cand, "add", "-A")
    git(cand, "commit", "-m", name)
    return cand, git(cand, "rev-parse", "HEAD")


def make_state(tmp, target, base, entries):
    data = {
        "round_no": 3,
        "ticket": TICKET_NAME,
        "base_sha": base,
        "started_at": 0,
        "target_path": str(target),
        "profile_path": "contest-target.json",
        "profile_sha256": blob_sha(target, f"{base}:contest-target.json"),
        "profile_mode": "PROFILE",
        "agents": entries,
    }
    path = tmp / "state.json"
    path.write_text(json.dumps(data, indent=2))
    return path


def entry(name, path, commit, base, provider="p", model="m"):
    return {"agent": {"name": name, "provider_id": provider, "model_id": model},
            "workspace": {"agent": name, "path": str(path),
                          "branch": f"contest/03/{name}", "base_sha": base,
                          "kind": "clone"},
            "state": "READY", "commit": commit, "deadline_commit": False}


def wired(tmp_path):
    target, base = build_target(tmp_path)
    good, good_sha = make_candidate(target, tmp_path, "good", "5")
    bad, bad_sha = make_candidate(target, tmp_path, "bad", "6")
    bundle = make_bundle(tmp_path, base, target)
    (tmp_path / "acceptance.json").write_text(json.dumps({
        "A1": "GET /value returns 5",
        "A2": "the probe does not inherit secrets or proxies",
    }))
    review = ic.review_pack(
        bundle, lambda prompt: json.dumps({
            "verdict": "approve", "findings": [],
            "covered_acceptance_ids": ["A1", "A2"],
        }), ticket=TICKET_TEXT, acceptance_ids=["A1", "A2"],
        reviewer=ic.Identity("reviewer", "http://review", "m"))
    pins = {
        "round_no": 3,
        "target": str(target.resolve()),
        "git_common_dir": git(target, "rev-parse", "--path-format=absolute", "--git-common-dir"),
        "ticket_path": f"epic-tasks/{TICKET_NAME}",
        "ticket_blob_sha256": git(target, "rev-parse", f"{base}:epic-tasks/{TICKET_NAME}"),
        "acceptance_map_sha256": ic.load_acceptance_map(tmp_path / "acceptance.json")[1],
        "base_sha": base,
        "target_profile_sha256": blob_sha(target, f"{base}:contest-target.json"),
    }
    approval = ic.approve_pack(
        bundle, ic.Identity("human", "http://human", "h"),
        author=ic.Identity("author", "http://author", "a"),
        reviewer=review.reviewer,
        entrants=[ic.Identity("p", "", "m"), ic.Identity("p", "", "m2")],
        pins=pins)
    state = make_state(tmp_path, target, base, [
        entry("good", good, good_sha, base),
        entry("bad", bad, bad_sha, base, model="m2"),
    ])
    return target, base, bundle, approval, state


def test_http_probe_base_two_candidates_same_checks(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "inherited-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://inherited-proxy")
    target, base, bundle, approval, state = wired(tmp_path)
    out = tmp_path / "out"
    summary = ic.run_blackbox(state, bundle, target=target, output=out)
    assert summary["status"] == "RUN"
    rows = {row["name"]: row for row in summary["comparison"]["candidates"]}
    assert rows["good"]["status"] == "PASS"
    assert rows["good"]["improvements"] == 1  # /value improved
    assert rows["good"]["unchanged"] == 1     # no secret leaked
    assert rows["bad"]["status"] == "FAIL"
    assert rows["bad"]["baseline_differences"] == 1
    assert rows["bad"]["unchanged"] == 1
    records = [json.loads(p.read_text()) for p in (out / "results").glob("*.json")]
    by_candidate = {}
    for record in records:
        by_candidate.setdefault(record["candidate"], []).append(record)
    assert set(by_candidate) == {"base", "good", "bad"}
    for name, probes in by_candidate.items():
        assert len(probes) == 1
        record = probes[0]
        assert [check["id"] for check in record["checks"]] == ["http", "no_secrets"]
        assert record["probe_id"] == "http"
        assert len(record["candidate_sha"]) == 40
    # The base failed /value but did not leak; the good candidate passed both.
    base_record = by_candidate["base"][0]
    assert base_record["status"] == "FAIL"
    good_record = by_candidate["good"][0]
    assert good_record["status"] == "PASS"
    assert {c["id"]: c["status"] for c in good_record["checks"]} == {
        "http": "PASS", "no_secrets": "PASS"}
    # The candidate source trees are untouched and scratch is cleaned.
    assert git(target, "status", "--porcelain") == ""
    assert git(tmp_path / "good", "status", "--porcelain") == ""
    assert not (out / "scratch").exists()


def test_bind_reports_infrastructure_error(tmp_path):
    import socket
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    occupied = blocker.getsockname()[1]
    try:
        _assert_bind_error(tmp_path, occupied)
    finally:
        blocker.close()


def test_timeout_kills_whole_process_group(tmp_path):
    marker = tmp_path / "grandchild-marker"
    child = f"import time; time.sleep(1); open({marker!r}, 'w').write('x')"
    code = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        "time.sleep(30)\n"
    )
    probe = {
        "id": "hang",
        "argv": [sys.executable, "-c", code],
        "timeout_sec": 1,
        "needs_port": False,
        "checks": [{"id": "c", "expectation": "e", "acceptance_ids": ["A1"]}],
    }
    record = ic.run_probe(probe, tmp_path, pack_dir=None, timeout_sec=1)
    assert record["status"] == "ERROR"
    assert "timeout" in record["reason"]
    time.sleep(1.5)
    assert not marker.exists(), "the probe's process group survived the timeout"


def test_missing_and_invalid_result_are_errors(tmp_path):
    missing = {
        "id": "missing", "argv": [sys.executable, "-c", "pass"],
        "timeout_sec": 5, "needs_port": False,
        "checks": [{"id": "c", "expectation": "e", "acceptance_ids": ["A1"]}],
    }
    record = ic.run_probe(missing, tmp_path, pack_dir=None)
    assert record["status"] == "ERROR"
    assert "missing RESULT_FILE" in record["reason"]

    invalid = {
        "id": "invalid", "argv": [sys.executable, "-c",
                                 "open(__import__('os').environ['RESULT_FILE'], 'w').write('not json')"],
        "timeout_sec": 5, "needs_port": False,
        "checks": [{"id": "c", "expectation": "e", "acceptance_ids": ["A1"]}],
    }
    record = ic.run_probe(invalid, tmp_path, pack_dir=None)
    assert record["status"] == "ERROR"
    assert "not valid JSON" in record["reason"]


def _assert_bind_error(tmp_path, occupied):
    probe = {
        "id": "bind",
        "argv": [sys.executable, "-c",
                 "import os, socket\n"
                 "socket.socket().bind(('127.0.0.1', int(os.environ['PORT'])))\n"],
        "timeout_sec": 10,
        "needs_port": True,
        "checks": [{"id": "c", "expectation": "e", "acceptance_ids": ["A1"]}],
    }
    record = ic.run_probe(probe, tmp_path, pack_dir=None, port=occupied)
    assert record["status"] == "ERROR"
    assert "infrastructure" in record["reason"] and "bind" in record["reason"]
