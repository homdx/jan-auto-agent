"""FIX-336 regression guards: probe sandbox, archive safety and strict schemas."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.contest import interface_check as ic  # noqa: E402


def _pack_dict(version=1):
    return {
        "version": version,
        "pack_id": "pack",
        "required": True,
        "ticket_sha": "a" * 40,
        "base_sha": "b" * 40,
        "target_profile_sha256": "c" * 64,
        "probes": [{
            "id": "cli",
            "argv": ["python3", "probes/check.py"],
            "timeout_sec": 5,
            "needs_port": False,
            "checks": [{"id": "c", "expectation": "e", "acceptance_ids": ["A1"]}],
        }],
    }


def test_pack_version_must_be_a_json_integer():
    assert ic._pack_from_dict(_pack_dict(1)).version == 1
    for bad in (1.0, True, "1", 2, 0, None, [1]):
        with pytest.raises(ic.PackError):
            ic._pack_from_dict(_pack_dict(bad))


def test_reject_private_test_imports_covers_tests_bugfix_and_aliases():
    rejected = [
        "import tests_bugfix\n",
        "import tests_bugfix.sub\n",
        "import tests_bugfix.sub as helper\n",
        "from tests_bugfix import helper\n",
        "from tests_bugfix.sub import helper as h\n",
        "import tests\n",
        "import tests.test_private as t\n",
        "from tests import test_private\n",
    ]
    for source in rejected:
        with pytest.raises(ic.PackError, match="imports private test module"):
            ic._reject_private_test_imports({"probes/check.py": source})
    allowed = [
        "import testsuite\n",
        "from my_tests import helper\n",
        "import tests_bugfix_extra\n",
        "from contests import thing\n",
    ]
    for source in allowed:
        ic._reject_private_test_imports({"probes/check.py": source})


def test_approve_pack_revalidates_private_test_imports(tmp_path):
    bundle = tmp_path / "bundle"
    (bundle / "probes").mkdir(parents=True)
    (bundle / "probes" / "check.py").write_text(
        "from tests_bugfix.sub import helper\n", encoding="utf-8")
    ic.BlackBoxPack.from_dict(_pack_dict(1)).save(bundle)
    with pytest.raises(ic.PackError, match="imports private test module"):
        ic.approve_pack(
            bundle, ic.Identity("human", "http://h", "h"),
            author=ic.Identity("author", "http://a", "a"),
            reviewer=ic.Identity("reviewer", "http://r", "r"),
            entrants=[ic.Identity("p", "", "m")],
            pins={})


def _tar_bytes(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for info, payload in entries:
            if payload is not None:
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
            else:
                archive.addfile(info)
    buffer.seek(0)
    return buffer


def _regular(name, data=b"x"):
    info = tarfile.TarInfo(name)
    info.type = tarfile.REGTYPE
    return info, data


def _symlink(name, target):
    info = tarfile.TarInfo(name)
    info.type = tarfile.SYMTYPE
    info.linkname = target
    return info, None


def _hardlink(name, target):
    info = tarfile.TarInfo(name)
    info.type = tarfile.LNKTYPE
    info.linkname = target
    return info, None


def _fifo(name):
    info = tarfile.TarInfo(name)
    info.type = tarfile.FIFOTYPE
    return info, None


@pytest.mark.parametrize("label,entries", [
    ("absolute", [_regular("/etc/evil", b"x")]),
    ("traversal", [_regular("../evil", b"x")]),
    ("out-of-root link", [_regular("real.txt"), _symlink("link", "../../outside")]),
    ("absolute link", [_regular("real.txt"), _symlink("link", "/etc/passwd")]),
    ("nested link", [_regular("real.txt"), _symlink("one", "real.txt"),
                     _symlink("two", "one")]),
    ("nested path link", [_regular("real.txt"), _symlink("dir", "sub"),
                          _symlink("sub/link", "real.txt")]),
    ("hardlink", [_regular("real.txt"), _hardlink("hard", "real.txt")]),
    ("special fifo", [_fifo("pipe")]),
    ("broken link", [_symlink("broken", "missing.txt")]),
])
def test_safe_extract_rejects_unsafe_archive_entries_before_use(tmp_path, label, entries):
    destination = tmp_path / "dest"
    with tarfile.open(fileobj=_tar_bytes(entries), mode="r:") as archive:
        with pytest.raises(ic.PackError):
            ic._safe_extract(archive, destination)
    assert not any(destination.rglob("*")), label


def test_safe_extract_keeps_normal_file_and_repo_local_single_hop_link(tmp_path):
    destination = tmp_path / "dest"
    entries = [
        _regular("tests/real.py", b"def test_real():\n    assert True\n"),
        _symlink("tests/tier_link.py", "real.py"),
    ]
    with tarfile.open(fileobj=_tar_bytes(entries), mode="r:") as archive:
        ic._safe_extract(archive, destination)
    assert (destination / "tests" / "real.py").read_text() == \
        "def test_real():\n    assert True\n"
    link = destination / "tests" / "tier_link.py"
    assert link.is_symlink()
    assert os.readlink(link) == "real.py"
    assert link.read_text() == "def test_real():\n    assert True\n"


def test_materialize_commit_rejects_out_of_tree_symlink(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "real.txt").write_text("ok\n", encoding="utf-8")
    os.symlink("../outside", repo / "escape")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.strip()
    with pytest.raises(ic.PackError):
        ic.materialize_commit(repo, sha, tmp_path / "tree")
    assert not (tmp_path / "tree" / "escape").exists()


def _git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return proc.stdout.strip()


def _repo_with_tests(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@e")
    _git(repo, "config", "user.name", "T")
    (repo / "tests").mkdir()
    (repo / "tests" / "real.py").write_text(
        "def test_real():\n    assert True\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_worktree_selector_keeps_single_hop_and_rejects_nested_and_broken_links(tmp_path):
    from tools.contest import target_profile as tp

    repo, base = _repo_with_tests(tmp_path)
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "wt/336", str(wt), base)
    (wt / "tests" / "single.py").symlink_to("real.py")
    (wt / "tests" / "nested.py").symlink_to("single.py")
    (wt / "tests" / "broken.py").symlink_to("missing.py")
    outside = tmp_path / "outside.py"
    outside.write_text("def test_outside():\n    assert True\n", encoding="utf-8")
    (wt / "tests" / "escape.py").symlink_to(outside)
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "links")
    selected = set(tp.select_changed_files(wt, base, ("tests",), head=False))
    assert "tests/single.py" in selected
    assert "tests/nested.py" not in selected
    assert "tests/broken.py" not in selected
    assert "tests/escape.py" not in selected


def test_committed_selector_keeps_single_hop_link_and_rejects_nested(tmp_path):
    from tools.contest import target_profile as tp

    repo, base = _repo_with_tests(tmp_path)
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "wt/336c", str(wt), base)
    (wt / "tests" / "single.py").symlink_to("real.py")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "single hop")
    assert "tests/single.py" in tp.select_changed_files(wt, base, ("tests",), head=True)
    (wt / "tests" / "nested.py").symlink_to("single.py")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "nested")
    with pytest.raises(tp.TargetConfigError):
        tp.select_changed_files(wt, base, ("tests",), head=True)


def test_boundary_digest_is_part_of_the_cell_input_digest(monkeypatch):
    from tools.contest import isolation

    first = ic._boundary_digest()
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "runtime", "other")
    second = ic._boundary_digest()
    assert second != first
    kwargs = dict(round_no=1, leg=1, target="t", ticket_sha="a" * 40,
                  approval_digest="b" * 64, pack_hash="c" * 64,
                  profile_sha="d" * 64, runner_version=ic.RUNNER_VERSION,
                  timeout_policy="p", base_sha="e" * 40, candidate_sha="f" * 40)
    assert ic._cell_input_digest(**kwargs, boundary_digest="one") != \
        ic._cell_input_digest(**kwargs, boundary_digest="two")


def test_failed_boundary_measurement_is_explicit_infrastructure_error(
        tmp_path, monkeypatch):
    from tools.contest import isolation

    marker = tmp_path / "launched"
    probe = {
        "id": "p",
        "argv": [sys.executable, "-c",
                 f"open({str(marker)!r}, 'w').write('x')"],
        "timeout_sec": 5,
        "needs_port": False,
        "checks": [{"id": "c", "expectation": "e", "acceptance_ids": ["A1"]}],
    }
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "runtime_supported",
                        lambda self: True)
    monkeypatch.setattr(
        isolation.SandboxIsolationPolicy, "prove_candidate_denied",
        lambda self, *a, **k: isolation.IsolationProof.refused("forced boundary failure"))
    record = ic.run_probe(probe, tmp_path)
    assert record["status"] == "ERROR"
    assert record["infrastructure"] is True
    assert "infrastructure" in record["reason"]
    assert "forced boundary failure" in record["reason"]
    assert not marker.exists()


def _sandbox_supported():
    try:
        from tools.contest.isolation import SandboxIsolationPolicy
        return SandboxIsolationPolicy.discover().runtime_supported()
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _sandbox_supported(),
                    reason="requires a working bubblewrap runtime")
@pytest.mark.xdist_group("port_bound_http_servers")
def test_real_probe_sandbox_confines_inputs_and_cleans_timeout(tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "visible.txt").write_text("CANDIDATE", encoding="utf-8")
    private = tmp_path / "private-fixture"
    private.mkdir()
    (private / "secret.txt").write_text("PRIVATE_SENTINEL", encoding="utf-8")
    approval = tmp_path / "approval.json"
    approval.write_text("{}", encoding="utf-8")

    bundle = tmp_path / "bundle"
    (bundle / "probes").mkdir(parents=True)
    (bundle / "probes" / "probe.py").write_text(
        "import json, os, socket, time\n"
        "checks = []\n"
        "try:\n"
        "    open(os.environ['PRIVATE_SENTINEL'], encoding='utf-8').read()\n"
        "    checks.append({'id': 'private', 'status': 'FAIL', 'detail': 'read'})\n"
        "except OSError:\n"
        "    checks.append({'id': 'private', 'status': 'PASS', 'detail': 'denied'})\n"
        "try:\n"
        "    open(os.environ['APPROVAL_SENTINEL'], encoding='utf-8').read()\n"
        "    checks.append({'id': 'approval', 'status': 'FAIL', 'detail': 'read'})\n"
        "except OSError:\n"
        "    checks.append({'id': 'approval', 'status': 'PASS', 'detail': 'denied'})\n"
        "checks.append({'id': 'candidate', 'status': 'PASS' if open(\n"
        "    os.path.join(os.environ['CANDIDATE_ROOT'], 'visible.txt')).read() == "
        "'CANDIDATE' else 'FAIL', 'detail': 'read'})\n"
        "try:\n"
        "    open(os.path.join(os.environ['CANDIDATE_ROOT'], 'unexpected.txt'), "
        "'w').write('not allowed')\n"
        "    checks.append({'id': 'candidate_write', 'status': 'FAIL', "
        "'detail': 'candidate tree was writable'})\n"
        "except OSError:\n"
        "    checks.append({'id': 'candidate_write', 'status': 'PASS', "
        "'detail': 'candidate tree is read-only'})\n"
        "with open(os.environ['RESULT_FILE'], 'w', encoding='utf-8') as f:\n"
        "    json.dump({'version': 1, 'probe_id': 'p', 'checks': checks}, f)\n",
        encoding="utf-8")
    probe = {
        "id": "p", "argv": [sys.executable, "probes/probe.py"], "timeout_sec": 10,
        "needs_port": False,
        "checks": [
            {"id": "private", "expectation": "private denied", "acceptance_ids": ["A1"]},
            {"id": "approval", "expectation": "approval denied", "acceptance_ids": ["A2"]},
            {"id": "candidate", "expectation": "candidate readable", "acceptance_ids": ["A3"]},
            {"id": "candidate_write", "expectation": "candidate read-only", "acceptance_ids": ["A4"]},
        ],
    }
    pack = _pack_dict(1)
    pack["probes"] = [probe]
    ic.BlackBoxPack.from_dict(pack).save(bundle)
    record = ic.run_probe(
        probe, candidate, pack_dir=bundle,
        extra_env={"PRIVATE_SENTINEL": str(private / "secret.txt"),
                   "APPROVAL_SENTINEL": str(approval)},
        scratch_root=tmp_path / "scratch")
    assert record["status"] == "PASS", record
    assert {c["id"]: c["status"] for c in record["checks"]} == {
        "private": "PASS", "approval": "PASS", "candidate": "PASS",
        "candidate_write": "PASS"}
    assert not (candidate / "unexpected.txt").exists()

    marker = tmp_path / "grandchild-marker"
    child = f"import time; time.sleep(1); open({str(marker)!r}, 'w').write('x')"
    (bundle / "probes" / "hang.py").write_text(
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        "time.sleep(30)\n", encoding="utf-8")
    timeout_probe = {
        "id": "hang", "argv": [sys.executable, "probes/hang.py"], "timeout_sec": 1,
        "needs_port": False,
        "checks": [{"id": "c", "expectation": "e", "acceptance_ids": ["A1"]}],
    }
    timed = ic.run_probe(timeout_probe, candidate, pack_dir=bundle,
                         scratch_root=tmp_path / "scratch2")
    assert timed["status"] == "ERROR"
    assert "timeout" in timed["reason"]
    import time as _time
    _time.sleep(1.5)
    assert not marker.exists()


def test_run_probe_never_reuses_a_stale_result_file(tmp_path):
    """A previous result file is cleared before the probe runs."""
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    scratch = tmp_path / "scratch"
    result_file = scratch / "result" / "result.json"
    result_file.parent.mkdir(parents=True)
    result_file.write_text(json.dumps({
        "version": 1, "probe_id": "p",
        "checks": [{"id": "c", "status": "PASS", "detail": "stale"}],
    }), encoding="utf-8")
    probe = {
        "id": "p", "argv": [sys.executable, "-c", "pass"], "timeout_sec": 5,
        "needs_port": False,
        "checks": [{"id": "c", "expectation": "e", "acceptance_ids": ["A1"]}],
    }
    record = ic.run_probe(probe, candidate, scratch_root=scratch,
                          result_file=result_file)
    assert record["status"] == "ERROR"


def test_run_probe_rejects_result_file_outside_scratch(tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    probe = {
        "id": "p", "argv": [sys.executable, "-c", "pass"], "timeout_sec": 5,
        "needs_port": False,
        "checks": [{"id": "c", "expectation": "e", "acceptance_ids": ["A1"]}],
    }
    outside = tmp_path / "host-owned.json"
    record = ic.run_probe(probe, candidate, scratch_root=tmp_path / "scratch",
                          result_file=outside)
    assert record["status"] == "ERROR"
    assert "inside the dedicated probe scratch" in record["reason"]
    assert not outside.exists()


def test_run_probe_rejects_symlink_result_file(tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    outside = tmp_path / "host-owned.json"
    outside.write_text("leave this unchanged", encoding="utf-8")
    link = scratch / "result.json"
    link.symlink_to(outside)
    probe = {
        "id": "p", "argv": [sys.executable, "-c", "pass"], "timeout_sec": 5,
        "needs_port": False,
        "checks": [{"id": "c", "expectation": "e", "acceptance_ids": ["A1"]}],
    }
    record = ic.run_probe(probe, candidate, scratch_root=scratch,
                          result_file=link)
    assert record["status"] == "ERROR"
    assert "RESULT_FILE cannot be a symlink" in record["reason"]
    assert outside.read_text(encoding="utf-8") == "leave this unchanged"


def test_worktree_and_committed_selectors_preserve_repo_local_tier_links(tmp_path):
    from tools.contest import target_profile as tp

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@e")
    _git(repo, "config", "user.name", "T")
    (repo / "tests").mkdir()
    (repo / "tests" / "real.py").write_text(
        "def test_real():\n    assert True\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")

    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "wt/336tier", str(wt), base)
    tier = wt / ".smoke_tests"
    tier.mkdir()
    (tier / "tier.py").symlink_to("../tests/real.py")
    assert set(tp.select_changed_files(
        wt, base, (".smoke_tests",), head=False)) == {".smoke_tests/tier.py"}
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "tier link")
    assert set(tp.select_changed_files(
        wt, base, (".smoke_tests",), head=True)) == {".smoke_tests/tier.py"}

    # A nested link is never followed in either mode.
    (tier / "nested.py").symlink_to("tier.py")
    assert set(tp.select_changed_files(
        wt, base, (".smoke_tests",), head=False)) == {".smoke_tests/tier.py"}
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "nested link")
    with pytest.raises(tp.TargetConfigError):
        tp.select_changed_files(wt, base, (".smoke_tests",), head=True)

    # A broken link never counts as a passing test.
    (tier / "broken.py").symlink_to("../tests/missing.py")
    assert set(tp.select_changed_files(
        wt, base, (".smoke_tests",), head=False)) == {".smoke_tests/tier.py"}
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "broken link")
    with pytest.raises(tp.TargetConfigError):
        tp.select_changed_files(wt, base, (".smoke_tests",), head=True)


def test_comparison_carries_explicit_infrastructure_evidence():
    pack = ic.BlackBoxPack.from_dict(_pack_dict(1))
    infra = {"status": "ERROR", "reason": "infrastructure: proof failed",
             "checks": [], "infrastructure": True}
    eligible = [{"name": "c1", "commit": "d" * 40}]
    comparison = ic.build_comparison(
        1, 1, "target", "b" * 40, pack, "e" * 64,
        {"base::cli": dict(infra)}, {"c1": {"probes": {"cli": dict(infra)}}}, eligible)
    candidate = comparison["candidates"][0]
    assert candidate["status"] == "ERROR"
    assert candidate["infrastructure"] is True
    assert candidate["regressions"] == 0
    assert comparison["rows"]
    assert all(row["infrastructure"] for row in comparison["rows"])


def test_observer_isolation_identity_tracks_boundary_and_runner(monkeypatch):
    from tools.contest import blackbox_observer as bo

    policy = bo.IsolationPolicy()
    monkeypatch.setattr(ic, "_boundary_digest", lambda: "1" * 64, raising=False)
    first = bo._isolation_identity(policy)
    monkeypatch.setattr(ic, "_boundary_digest", lambda: "2" * 64, raising=False)
    second = bo._isolation_identity(policy)
    assert second != first
    monkeypatch.setattr(ic, "RUNNER_VERSION", "other-runner")
    third = bo._isolation_identity(policy)
    assert third != second


def test_observer_drops_stale_pass_on_infrastructure_result(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from tools.contest import blackbox_observer as bo
    from tests.test_contest_blackbox_observer_330 import _auto_inputs

    observer, _target, _base, _state, _acceptance, private, _log = _auto_inputs(tmp_path)
    private.mkdir(parents=True, exist_ok=True, mode=0o700)
    bundle = private / "bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / ic.PACK_FILE).write_text("{}", encoding="utf-8")
    observer._state.pack_path = str(bundle)
    observer._state.blackbox_status = [{"candidate": "c1", "status": "PASS"}]
    observer._state.result_digest = "d" * 64
    monkeypatch.setattr(observer, "_ready_candidates",
                        lambda rs: ([{"name": "c1", "commit": "x" * 40}], []))
    monkeypatch.setattr(ic, "run_blackbox", lambda *a, **k: {
        "status": "RUN",
        "comparison": {"candidates": [{
            "name": "c1", "commit": "x" * 40, "status": "ERROR",
            "infrastructure": True,
            "probes": [{"probe_id": "cli", "infrastructure": True,
                        "status": "ERROR"}]}]},
    })
    observer._run(SimpleNamespace())
    assert observer._state.stage == bo.STAGE_NOT_RUN
    assert not observer._state.blackbox_status
    assert observer._state.result_digest == ""
    assert "infrastructure" in observer._state.reason
