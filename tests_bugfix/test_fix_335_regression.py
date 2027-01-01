"""FIX-335 regression guards: one measured runtime for entrants, tests and rework."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


def _fixture_dirs(tmp_path):
    private = tmp_path / "private-observer"
    candidate = tmp_path / "candidate"
    private.mkdir()
    candidate.mkdir()
    (private / "hidden.txt").write_text("PRIVATE_CANARY_6f7a", encoding="utf-8")
    (candidate / "visible.txt").write_text("CANDIDATE_VISIBLE", encoding="utf-8")
    return private, candidate


def test_fingerprint_tracks_env_paths_and_verifier_content(tmp_path):
    from tools.contest.isolation import _fingerprint

    private, candidate = _fixture_dirs(tmp_path)
    asset = tmp_path / "asset.bin"
    asset.write_text("AAAA", encoding="utf-8")
    verifier = tmp_path / "verify"
    verifier.write_text("#!/bin/sh\necho ISOLATED\n", encoding="utf-8")

    first = _fingerprint(private, [candidate], env_paths=[asset], verifier=verifier)
    asset.write_text("BBBB", encoding="utf-8")
    second = _fingerprint(private, [candidate], env_paths=[asset], verifier=verifier)
    assert second != first, "changed runtime bind asset must invalidate the proof"

    verifier.write_text("#!/bin/sh\necho OTHER\n", encoding="utf-8")
    third = _fingerprint(private, [candidate], env_paths=[asset], verifier=verifier)
    assert third != second, "changed verifier content at the same path must invalidate the proof"


def test_server_sandbox_mounts_narrow_plugin_and_worker_assets(tmp_path, monkeypatch):
    from tools.contest import isolation

    private, candidate = _fixture_dirs(tmp_path)
    binary = tmp_path / "bin" / "kilo"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    plugin = tmp_path / "pytest_plugin"
    plugin.mkdir()
    (plugin / "contest_pytest_workers.py").write_text("# plugin\n", encoding="utf-8")
    runtime = tmp_path / "out" / ".runtime"
    runtime.mkdir(parents=True)
    workers = runtime / "pytest-workers"
    workers.write_text("2\n", encoding="utf-8")

    seen = {}

    def prove(self, private_dir, candidate_paths, **kwargs):
        seen["prove"] = dict(kwargs)
        fp = isolation._fingerprint(
            private_dir, candidate_paths, kwargs.get("hidden_dirs", ()),
            kwargs.get("writable_paths", ()),
            env_paths=kwargs.get("env_paths", ()))
        return isolation.IsolationProof(ok=True, reason="ok", runtime="bwrap",
                                        fingerprint=fp)

    def build(self, private_dirs, candidate_paths, writable_paths, command, **kwargs):
        seen["build"] = (list(private_dirs), list(writable_paths), dict(kwargs))
        return ["bwrap", "--prefix"]

    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "runtime_supported",
                        lambda self: True)
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "prove_candidate_denied", prove)
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "build_argv", build)

    extra_env = {"PYTHONPATH": str(plugin),
                 "CONTEST_PYTEST_WORKERS_FILE": str(workers)}
    isolation.server_sandbox(str(binary), str(private), [str(candidate)],
                             str(tmp_path / "out"), extra_env=extra_env)
    env_paths = {Path(p).resolve() for p in seen["prove"]["env_paths"]}
    assert plugin.resolve() in env_paths
    assert runtime.resolve() in env_paths
    assert (tmp_path / "out").resolve() not in env_paths
    assert all(not Path(p).resolve().is_relative_to(private.resolve())
               for p in env_paths)


def test_workflow_private_revision_without_observer_dir(tmp_path, monkeypatch):
    from tools.contest import cli, workflow as wf
    from tests.test_contest_workflow import make_target

    repo, base = make_target(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    driver = wf.WorkflowDriver(target=repo)
    state = wf.WorkflowState(workflow_id="w", target=str(repo), ticket_number=1,
                             ticket_commit_sha=base,
                             model_review={"public_behavior": "required"})
    seen = []
    monkeypatch.setattr(cli, "cmd_run", lambda args: seen.append(args) or 0)
    old = os.umask(0o022)
    try:
        driver._invoke_runner(driver._run_argv(state, resume=False), state=state)
    finally:
        os.umask(old)
    assert len(seen) == 1
    private = Path(seen[0].isolation_private_dir)
    assert private == wf._private_dir(driver, state)
    assert private.is_dir()
    assert private.stat().st_mode & 0o777 == 0o700
    acceptance = private / "acceptance.json"
    acceptance.write_text("{}", encoding="utf-8")
    acceptance.chmod(0o644)
    driver._invoke_runner(driver._run_argv(state, resume=True), state=state)
    assert acceptance.stat().st_mode & 0o777 == 0o600


def test_workflow_dry_run_passes_private_path_without_creating_it(tmp_path, monkeypatch):
    from tools.contest import cli, workflow as wf
    from tests.test_contest_workflow import make_target

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo, base = make_target(tmp_path)
    driver = wf.WorkflowDriver(target=repo)
    state = wf.WorkflowState(workflow_id="dry", target=str(repo), ticket_number=1,
                             ticket_commit_sha=base,
                             model_review={"public_behavior": "required"})
    seen = []
    monkeypatch.setattr(cli, "cmd_run", lambda args: seen.append(args) or 0)
    driver._invoke_runner(driver._run_argv(state, resume=False) + ["--dry-run"],
                          state=state)

    expected = wf._private_dir(driver, state)
    assert len(seen) == 1
    assert seen[0].isolation_private_dir == expected
    assert not expected.exists()
    assert not (tmp_path / "home").exists()


def test_direct_dry_run_fails_when_proof_fails_and_writes_nothing(tmp_path, monkeypatch, capsys):
    from tools.contest import cli, isolation
    from tests.test_contest_cli import _target_sandbox

    host, repo = _target_sandbox(tmp_path)
    monkeypatch.chdir(host)
    private = tmp_path / "new-observer"
    monkeypatch.setenv("CONTEST_ISOLATION_PRIVATE_DIR", str(private))
    monkeypatch.delenv("CONTEST_ISOLATION_SANDBOX", raising=False)
    monkeypatch.setenv("CONTEST_GATE_API_KEY", "offline")
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "runtime_supported",
                        lambda self: True)
    monkeypatch.setattr(
        isolation.SandboxIsolationPolicy, "prove_candidate_denied",
        lambda self, *a, **k: isolation.IsolationProof.refused("forced failure"))
    out = tmp_path / "new-output"
    code = cli.main(["run", "--ticket", "1", "--target", str(repo),
                     "--roster", str(host / "contest.ini"),
                     "--no-tests", "--no-gate", "--dry-run", "--out", str(out)])
    assert code != 0
    assert not private.exists()
    assert not out.exists()


def test_isolation_check_policy_refuses_verifier_replaced_after_setup(tmp_path, monkeypatch):
    from tools.contest import blackbox_observer as bo
    from tools.contest.isolation import IsolationProof

    private, candidate = _fixture_dirs(tmp_path)
    verifier = tmp_path / "verify"
    verifier.write_text("#!/bin/sh\ncat >/dev/null\necho ISOLATED\n", encoding="utf-8")
    verifier.chmod(0o700)

    class Measured:
        def prove_candidate_denied(self, private_dir, candidate_paths, **kwargs):
            return IsolationProof(ok=True, reason="measured", runtime="bwrap")

    monkeypatch.setattr(bo, "_built_in_isolation_policy", lambda: Measured())
    policy = bo.isolation_from_check(verifier, tmp_path / "target",
                                     tmp_path / "state" / "state.json")
    assert bo.check_isolation(private, [candidate], policy)[0]
    first_identity = bo._isolation_identity(policy)

    verifier.write_text("#!/bin/sh\ncat >/dev/null\necho ISOLATED # changed\n", encoding="utf-8")
    assert bo._isolation_identity(policy) != first_identity
    ok, reason = bo.check_isolation(private, [candidate], policy)
    assert not ok
    assert "verifier changed" in reason


def test_stale_environment_sandbox_spec_is_not_used(tmp_path, monkeypatch):
    from tools.contest import kilo_client

    monkeypatch.setenv("CONTEST_ISOLATION_SANDBOX", json.dumps(
        {"private": str(tmp_path / "p"), "workspaces": [], "base_dir": str(tmp_path)}))
    monkeypatch.setattr(kilo_client, "_free_port", lambda: 23456)
    monkeypatch.setattr(kilo_client, "_http_status", lambda url, timeout=0: 200)

    class FakeProc:
        pid = 4242

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(kilo_client.subprocess, "Popen",
                        lambda *a, **k: FakeProc())
    log = tmp_path / "serve.log"
    server = kilo_client.KiloServer.spawn(str(tmp_path / "kilo"), log_path=str(log))
    assert server._base_url.endswith(":23456")
    server.close()


def test_isolation_check_alone_cannot_authorize_missing_runtime(tmp_path, monkeypatch):
    from tools.contest import blackbox_observer as bo
    from tools.contest import isolation

    private, candidate = _fixture_dirs(tmp_path)
    verifier = tmp_path / "host" / "verify"
    verifier.parent.mkdir()
    verifier.write_text("#!/bin/sh\ncat >/dev/null\necho ISOLATED\n", encoding="utf-8")
    verifier.chmod(0o700)

    broken = isolation.SandboxIsolationPolicy()
    broken._bwrap = None
    monkeypatch.setattr(bo, "_built_in_isolation_policy", lambda: broken)
    policy = bo.isolation_from_check(verifier, tmp_path / "target", tmp_path / "out" / "state.json")
    ok, reason = bo.check_isolation(private, [candidate], policy)
    assert not ok
    assert "bubblewrap" in reason or "isolation" in reason


def test_private_files_owner_only_under_umask_022(tmp_path):
    from tools.contest import blackbox_observer as bo

    private = tmp_path / "private"
    old = os.umask(0o022)
    try:
        path = bo.write_acceptance_map(private, [{"id": "A1", "text": "works"}])
    finally:
        os.umask(old)
    assert path.stat().st_mode & 0o777 == 0o600
    assert private.stat().st_mode & 0o777 == 0o700


def test_write_pytest_workers_creates_the_runtime_directory(tmp_path):
    """The narrow `.runtime` worker copy can be written directly, atomically."""
    from tools.contest import runner

    workers = tmp_path / "leg" / runner.RUNTIME_WORKERS_FILE
    runner.write_pytest_workers(workers, 2)
    assert workers.read_text(encoding="utf-8") == "2\n"
    assert workers.parent.stat().st_mode & 0o777 == 0o700


def test_fingerprint_verify_rejects_changed_env_dir_and_verifier(tmp_path):
    """A stored proof is invalidated by a changed runtime bind file or verifier."""
    import time
    from tools.contest import isolation

    private, candidate = _fixture_dirs(tmp_path)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    asset = runtime / "pytest-workers"
    asset.write_text("2\n", encoding="utf-8")
    verifier = tmp_path / "verify"
    verifier.write_text("#!/bin/sh\necho ISOLATED\n", encoding="utf-8")
    policy = isolation.SandboxIsolationPolicy(proof_ttl=600)
    fingerprint = isolation._fingerprint(
        private, [candidate], env_paths=[runtime], verifier=verifier)
    proof = isolation.IsolationProof(
        ok=True, reason="measured", fingerprint=fingerprint,
        checked_at=time.time())

    asset.write_text("3\n", encoding="utf-8")
    changed_env = policy.verify(
        proof, private_dir=private, candidate_paths=[candidate],
        env_paths=[runtime], verifier=verifier)
    assert not changed_env.ok
    assert "fingerprint changed" in changed_env.reason

    asset.write_text("2\n", encoding="utf-8")
    verifier.write_text("#!/bin/sh\necho OTHER\n", encoding="utf-8")
    changed_verifier = policy.verify(
        proof, private_dir=private, candidate_paths=[candidate],
        env_paths=[runtime], verifier=verifier)
    assert not changed_verifier.ok
    assert "fingerprint changed" in changed_verifier.reason


def test_fingerprint_hashes_large_runtime_files_and_fails_closed(tmp_path, monkeypatch):
    from tools.contest import isolation

    private, candidate = _fixture_dirs(tmp_path)
    runtime = tmp_path / "runtime-large"
    runtime.mkdir()
    asset = runtime / "runtime.whl"
    asset.write_bytes(b"A" * ((1 << 20) + 32))
    first = isolation._fingerprint(private, [candidate], env_paths=[runtime])
    asset.write_bytes(b"B" * ((1 << 20) + 32))
    second = isolation._fingerprint(private, [candidate], env_paths=[runtime])
    assert second != first

    def unreadable(*_args, **_kwargs):
        raise OSError("fixture unreadable")

    monkeypatch.setattr(isolation, "_file_content_digest", unreadable)
    with pytest.raises(OSError, match="fixture unreadable"):
        isolation._fingerprint(private, [candidate], env_paths=[runtime])


def test_private_dir_never_changes_existing_operator_root_and_refuses_symlink(tmp_path):
    from tools.contest.isolation import ensure_private_dir

    root = tmp_path / "operator-root"
    root.mkdir(mode=0o755)
    ensure_private_dir(root / "workflow" / "revision", root=root)
    assert root.stat().st_mode & 0o777 == 0o755
    assert (root / "workflow").stat().st_mode & 0o777 == 0o700
    assert (root / "workflow" / "revision").stat().st_mode & 0o777 == 0o700

    alias = root / "alias"
    alias.symlink_to(root / "workflow", target_is_directory=True)
    with pytest.raises(PermissionError, match="symlink"):
        ensure_private_dir(alias / "revision-2", root=root)


def test_private_revision_hardens_descendants_and_rejects_links(tmp_path):
    from tools.contest.isolation import ensure_private_tree

    root = tmp_path / "operator-root"
    root.mkdir(mode=0o755)
    os.chmod(root, 0o755)
    revision = root / "workflow" / "1"
    revision.mkdir(mode=0o700, parents=True)
    child = revision / "packs"
    child.mkdir(mode=0o755)
    pack = child / "pack.json"
    pack.write_text("{}", encoding="utf-8")
    pack.chmod(0o644)

    ensure_private_tree(revision, root=root)
    assert root.stat().st_mode & 0o777 == 0o755
    assert child.stat().st_mode & 0o777 == 0o700
    assert pack.stat().st_mode & 0o777 == 0o600

    link = child / "escape"
    link.symlink_to(tmp_path / "external", target_is_directory=True)
    with pytest.raises(PermissionError, match="symlink"):
        ensure_private_tree(revision, root=root)


def test_existing_operator_directory_is_refused_without_chmod(tmp_path):
    from tools.contest.isolation import ensure_private_dir

    directory = tmp_path / "operator-dir"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    with pytest.raises(PermissionError, match="refusing to chmod operator path"):
        ensure_private_dir(directory)
    assert directory.stat().st_mode & 0o777 == 0o755


def test_private_text_and_worker_files_are_owner_only(tmp_path):
    from tools.contest.isolation import ensure_private_dir, write_private_text
    from tools.contest import runner

    private = tmp_path / "private"
    old = os.umask(0o022)
    try:
        ensure_private_dir(private)
        path = write_private_text(private / "contract.txt", "pinned contract")
        output = tmp_path / "out"
        output.mkdir()
        workers = output / runner.WORKERS_FILE
        runner.write_pytest_workers(workers, 3)
    finally:
        os.umask(old)
    runtime = output / runner.RUNTIME_WORKERS_FILE
    assert path.stat().st_mode & 0o777 == 0o600
    assert workers.stat().st_mode & 0o777 == 0o600
    assert runtime.stat().st_mode & 0o777 == 0o600
    assert runtime.parent.stat().st_mode & 0o777 == 0o700
    assert runtime.read_text(encoding="utf-8") == "3\n"


def test_pytest_worker_runtime_publish_error_is_not_swallowed(tmp_path, monkeypatch):
    from tools.contest import isolation, runner
    output = tmp_path / "out"
    output.mkdir()

    def fail(*_args, **_kwargs):
        raise PermissionError("runtime dir refused")

    monkeypatch.setattr(isolation, "ensure_private_dir", fail)
    with pytest.raises(PermissionError, match="runtime dir refused"):
        runner.write_pytest_workers(output / runner.WORKERS_FILE, 2)


def test_observer_state_and_acceptance_writes_fail_closed(tmp_path, monkeypatch):
    from tools.contest import blackbox_observer as observer, isolation

    def fail(*_args, **_kwargs):
        raise PermissionError("private path refused")

    monkeypatch.setattr(isolation, "ensure_private_dir", fail)
    with pytest.raises(PermissionError, match="private path refused"):
        observer._write_state(tmp_path / "state", observer.ObserverState())
    with pytest.raises(PermissionError, match="private path refused"):
        observer.write_acceptance_map(tmp_path / "acceptance", [{"id": "A1", "text": "ok"}])


def test_linked_worktree_is_detected_before_intake(tmp_path, monkeypatch, capsys):
    from tools.contest import cli
    from tests.test_contest_cli import _target_sandbox

    host, target = _target_sandbox(tmp_path)
    linked = tmp_path / "linked-target"
    subprocess.run(["git", "worktree", "add", "--detach", str(linked), "HEAD"],
                   cwd=target, check=True, capture_output=True)
    monkeypatch.chdir(host)
    intake_called = []
    monkeypatch.setattr(cli, "intake", lambda *a, **k: intake_called.append(True))
    code = cli.main(["run", "--ticket", "1", "--target", str(linked),
                     "--roster", str(host / "contest.ini"), "--no-gate", "--dry-run"])
    assert code != 0
    assert not intake_called
    assert "linked Git worktree" in capsys.readouterr().err


def test_runner_isolation_preflight_rejects_worktree_kind_before_proof(tmp_path, monkeypatch):
    from tools.contest import runner
    from tools.contest.isolation import BlackboxIsolationError

    private = tmp_path / "private"
    private.mkdir()
    workspace = SimpleNamespace(path=str(tmp_path / "linked"), kind="worktree")
    config = SimpleNamespace(isolation_private_dir=str(private), max_parallel=1)

    class MustNotMeasure:
        def prove_candidate_denied(self, *args, **kwargs):
            pytest.fail("linked workspace reached runtime proof")

    with pytest.raises(BlackboxIsolationError, match="linked worktree"):
        runner._isolation_preflight(config, str(private), MustNotMeasure(),
                                   [workspace], tmp_path / "out")


def test_valid_isolation_dry_run_uses_separate_temporary_roots(tmp_path, monkeypatch,
                                                               capsys):
    from tools.contest import cli, isolation
    from tests.test_contest_cli import _target_sandbox

    host, target = _target_sandbox(tmp_path)
    monkeypatch.chdir(host)
    monkeypatch.setenv("CONTEST_GATE_API_KEY", "offline")
    private = tmp_path / "operator-private"
    monkeypatch.setenv("CONTEST_ISOLATION_PRIVATE_DIR", str(private))
    out = tmp_path / "operator-output"
    measured = []

    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "runtime_supported",
                        lambda self: True)

    def prove(self, private_dir, candidate_paths, **kwargs):
        candidate = Path(candidate_paths[0])
        assert Path(private_dir) != candidate
        assert not Path(private_dir).is_relative_to(candidate)
        assert not candidate.is_relative_to(Path(private_dir))
        measured.append((Path(private_dir), candidate))
        return isolation.IsolationProof(ok=True, reason="measured", runtime="bwrap",
                                        fingerprint="test")

    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "prove_candidate_denied", prove)
    monkeypatch.setattr(cli, "prepare_round", lambda *a, **k: [])
    code = cli.main(["run", "--ticket", "1", "--target", str(target),
                     "--roster", str(host / "contest.ini"), "--no-gate", "--dry-run",
                     "--out", str(out)])
    assert code == cli.EXIT_OK
    assert measured
    assert not private.exists()
    assert not out.exists()
    assert "dry-run: no agent to prompt" in capsys.readouterr().err


@pytest.mark.xdist_group("port_bound_http_servers")
def test_real_bwrap_pytest_plugin_and_worker_update(tmp_path):
    from tools.contest import isolation, runner
    from tools.contest.cli import PYTEST_WORKERS_PLUGIN_DIR, _agent_env

    policy = isolation.SandboxIsolationPolicy.discover()
    if not policy.runtime_supported():
        pytest.skip("bubblewrap cannot create a user namespace on this host")
    private = tmp_path / "private-observer"
    private.mkdir()
    (private / "hidden.txt").write_text("PRIVATE_CANARY", encoding="utf-8")
    checkout = tmp_path / "host checkout"
    plugin = checkout / "tools" / "contest" / "pytest_plugin"
    plugin.mkdir(parents=True)
    shutil.copy2(PYTEST_WORKERS_PLUGIN_DIR / "contest_pytest_workers.py",
                 plugin / "contest_pytest_workers.py")
    (checkout / "checkout-sentinel.txt").write_text("HOST", encoding="utf-8")
    (plugin.parent / "parent-sentinel.txt").write_text("HOST", encoding="utf-8")
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    (workspace / "pytest.ini").write_text("[pytest]\naddopts = -n auto\n",
                                          encoding="utf-8")
    (workspace / "test_ok.py").write_text(
        "import os\n"
        "from contest_pytest_workers import _read_workers\n"
        "def test_ok():\n"
        "    expected = int(os.environ['EXPECT_WORKERS'])\n"
        "    assert _read_workers() == expected\n"
        "    assert os.getcwd() == os.environ['EXPECT_CWD']\n"
        "    assert os.environ['HOME'] == os.environ['EXPECT_HOME']\n"
        "    assert os.path.isdir(os.environ['HOME'])\n"
        "    assert not os.path.exists(os.environ['PRIVATE_DIR'])\n"
        "    assert not os.path.exists(os.environ['OUT_SENTINEL'])\n"
        "    assert not os.path.exists(os.environ['CHECKOUT_SENTINEL'])\n"
        "    assert not os.path.exists(os.environ['PARENT_SENTINEL'])\n"
        "    workers = os.environ['CONTEST_PYTEST_WORKERS_FILE']\n"
        "    assert os.path.exists(workers)\n"
        "    for target in (workers, os.environ['PLUGIN_FILE'],\n"
        "                   os.path.join(os.path.dirname(workers), 'new-file')):\n"
        "        try:\n"
        "            with open(target, 'a', encoding='utf-8') as handle:\n"
        "                handle.write('999\\n')\n"
        "        except OSError:\n"
        "            pass\n"
        "        else:\n"
        "            raise AssertionError('writable runtime asset: ' + target)\n"
        "    assert _read_workers() == expected\n",
        encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    (out / "round-output-sentinel.txt").write_text("OUT", encoding="utf-8")
    workers = out / runner.RUNTIME_WORKERS_FILE
    runner.write_pytest_workers(workers, 2)
    env = _agent_env(2)
    env["PYTHONPATH"] = str(plugin)
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "8"
    env["CONTEST_PYTEST_WORKERS_FILE"] = str(workers)
    binary = tmp_path / "kilo"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    prefix, updates = isolation.server_sandbox(
        str(binary), str(private), [str(workspace)], str(out), extra_env=env)
    child_env = {**os.environ, **updates}
    child_env.update({
        "EXPECT_WORKERS": "2",
        "EXPECT_CWD": str(workspace.resolve()),
        "EXPECT_HOME": updates["HOME"],
        "PRIVATE_DIR": str(private),
        "OUT_SENTINEL": str(out / "round-output-sentinel.txt"),
        "CHECKOUT_SENTINEL": str(checkout / "checkout-sentinel.txt"),
        "PARENT_SENTINEL": str(plugin.parent / "parent-sentinel.txt"),
        "PLUGIN_FILE": str(plugin / "contest_pytest_workers.py"),
    })
    cmd = prefix + ["/usr/bin/python3", "-m", "pytest", "-p", "no:cacheprovider",
                    "test_ok.py"]
    first = subprocess.run(cmd, cwd=workspace, env=child_env,
                           capture_output=True, text=True)
    assert first.returncode == 0, first.stdout + first.stderr
    assert re.search(r"created: 2/", first.stdout + first.stderr)
    runner.write_pytest_workers(workers, 3)
    child_env["EXPECT_WORKERS"] = "3"
    second = subprocess.run(cmd, cwd=workspace, env=child_env,
                            capture_output=True, text=True)
    assert second.returncode == 0, second.stdout + second.stderr
    assert re.search(r"created: 3/", second.stdout + second.stderr)
