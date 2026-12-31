"""Offline canary proof for the built-in Kilo-session isolation runtime.

This test uses a local Linux sandbox only. It never contacts Kilo, a provider,
or a remote VM. The private file must be invisible while a candidate fixture
mounted into the same runtime remains readable.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from types import SimpleNamespace
from tools.contest.isolation import (
    BlackboxIsolationError, IsolationProof, SandboxIsolationPolicy,
    _fingerprint)


def test_builtin_runtime_hides_private_canary_and_keeps_candidate_visible(tmp_path):
    """The test is intentionally red until the contest runtime owns the boundary."""
    if not shutil.which("bwrap"):
        pytest.skip("bubblewrap integration requires the supported local Linux runtime")

    from tools.contest.isolation import SandboxIsolationPolicy

    private = tmp_path / "private-observer"
    candidate = tmp_path / "candidate"
    private.mkdir()
    candidate.mkdir()
    canary = private / "hidden.txt"
    canary.write_text("PRIVATE_CANARY_6f7a", encoding="utf-8")
    visible = candidate / "visible.txt"
    visible.write_text("CANDIDATE_VISIBLE", encoding="utf-8")
    (candidate / "escape").symlink_to(private, target_is_directory=True)

    policy = SandboxIsolationPolicy.discover()
    if not policy.runtime_supported():
        pytest.skip("bubblewrap cannot create a user namespace on this host "
                    "(unsupported runtime prerequisite)")
    proof = policy.prove_candidate_denied(private, [candidate])

    assert proof.ok, proof.reason
    assert proof.private_denied is True
    assert proof.candidate_workspace_readable is True
    assert proof.symlink_escape_denied is True


def test_positive_proof_reports_each_operation(tmp_path):
    """Each denial and each readability is measured independently."""
    if not shutil.which("bwrap"):
        pytest.skip("bubblewrap integration requires the supported local Linux runtime")

    from tools.contest.isolation import SandboxIsolationPolicy

    private = tmp_path / "private-observer"
    candidate = tmp_path / "candidate"
    private.mkdir()
    candidate.mkdir()
    (private / "hidden.txt").write_text("PRIVATE_CANARY_6f7a", encoding="utf-8")
    (candidate / "visible.txt").write_text("CANDIDATE_VISIBLE", encoding="utf-8")
    (candidate / "escape").symlink_to(private, target_is_directory=True)

    policy = SandboxIsolationPolicy.discover()
    if not policy.runtime_supported():
        pytest.skip("bubblewrap cannot create a user namespace on this host "
                    "(unsupported runtime prerequisite)")
    proof = policy.prove_candidate_denied(private, [candidate])

    assert proof.ok, proof.reason
    assert proof.candidate_workspace_readable is True
    assert proof.private_list_denied is True
    assert proof.private_stat_denied is True
    assert proof.private_open_denied is True
    assert proof.private_read_denied is True
    assert proof.symlink_escape_denied is True
    assert proof.parent_traversal_denied is True
    assert proof.proc_exposure_denied is True


def test_disabled_user_namespaces_refuse_before_any_session(tmp_path, monkeypatch):
    """bwrap present but namespaces disabled is a named refusal, not a fallback."""
    from tools.contest import runner
    from tools.contest.isolation import (
        BlackboxIsolationError, SandboxIsolationPolicy)

    fake_bwrap = tmp_path / "bwrap"
    fake_bwrap.write_text(
        "#!/bin/sh\n"
        "echo 'bwrap: permission denied: unshare user namespace' >&2\n"
        "exit 1\n",
        encoding="utf-8")
    fake_bwrap.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    policy = SandboxIsolationPolicy()
    assert policy.runtime_supported() is False

    private = tmp_path / "private-observer"
    candidate = tmp_path / "candidate"
    private.mkdir()
    candidate.mkdir()
    (private / "hidden.txt").write_text("PRIVATE_CANARY_6f7a", encoding="utf-8")
    (candidate / "visible.txt").write_text("CANDIDATE_VISIBLE", encoding="utf-8")

    proof = policy.prove_candidate_denied(private, [candidate])
    assert not proof.ok
    assert "unprivileged user namespaces" in proof.reason

    monkeypatch.setattr(SandboxIsolationPolicy, "discover",
                        classmethod(lambda cls: policy))
    monkeypatch.setattr(runner, "Policy", lambda config: object())
    monkeypatch.setattr(runner, "_plan", lambda *args, **kwargs: [])
    calls = []

    def make_backend(workspace):
        calls.append(workspace)
        raise AssertionError("backend must not be created after a refusal")

    config = SimpleNamespace(isolation_private_dir=str(private), max_parallel=1)
    workspace = SimpleNamespace(path=str(candidate), base_sha="0" * 40)
    with pytest.raises(BlackboxIsolationError):
        runner.run_leg(config, 1, tmp_path / "ticket.md", [workspace],
                       make_backend=make_backend, out_dir=tmp_path / "out")
    assert calls == []


def test_server_sandbox_proof_and_launch_share_one_mount_spec(tmp_path, monkeypatch):
    """The canary proof and the real kilo serve argv use one mount specification."""
    from tools.contest import isolation

    private = tmp_path / "private-observer"
    workspace = tmp_path / "candidate"
    private.mkdir()
    workspace.mkdir()
    (private / "hidden.txt").write_text("PRIVATE_CANARY_6f7a", encoding="utf-8")
    (workspace / "visible.txt").write_text("CANDIDATE_VISIBLE", encoding="utf-8")
    binary = tmp_path / "bin" / "kilo"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)

    seen = {}

    def prove(policy, private_dir, candidate_paths, **kwargs):
        seen["prove"] = (private_dir, list(candidate_paths), dict(kwargs))
        fingerprint = isolation._fingerprint(
            private_dir, candidate_paths, kwargs.get("hidden_dirs", ()),
            kwargs.get("writable_paths", ()))
        return isolation.IsolationProof(ok=True, reason="ok", runtime="bwrap",
                                       fingerprint=fingerprint)

    def build(policy, private_dirs, candidate_paths, writable_paths, command, **kwargs):
        seen["build"] = (list(private_dirs), list(candidate_paths),
                         list(writable_paths), dict(kwargs))
        return ["bwrap", "--prefix"]

    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "runtime_supported",
                        lambda self: True)
    monkeypatch.setattr(isolation.SandboxIsolationPolicy,
                        "prove_candidate_denied", prove)
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "build_argv", build)

    prefix, updates = isolation.server_sandbox(
        str(binary), str(private), [str(workspace)], str(tmp_path / "out"))
    assert prefix == ["bwrap", "--prefix"]

    prove_private, prove_candidates, prove_kwargs = seen["prove"]
    build_private, build_candidates, build_writable, build_kwargs = seen["build"]
    assert Path(prove_private) == Path(build_private[0]) == private.resolve()
    assert [Path(p) for p in prove_candidates] == \
        [Path(p) for p in build_candidates] == [workspace.resolve()]
    assert [Path(p) for p in prove_kwargs["writable_paths"]] == \
        [Path(p) for p in build_writable]
    assert prove_kwargs["hidden_dirs"] == build_kwargs["hidden_dirs"]
    assert prove_kwargs["env_paths"] == build_kwargs["env_paths"]
    assert private.resolve() not in {Path(p) for p in build_writable}
    assert Path(updates["HOME"]).resolve() == (tmp_path / "out").resolve() / ".isolation-home"


def test_private_mount_point_refused_before_measurement(tmp_path, monkeypatch):
    """A private directory that is a mount point is refused, not measured."""
    from tools.contest import isolation
    from tools.contest.isolation import SandboxIsolationPolicy

    private = tmp_path / "private-observer"
    candidate = tmp_path / "candidate"
    private.mkdir()
    candidate.mkdir()
    (private / "hidden.txt").write_text("PRIVATE_CANARY_6f7a", encoding="utf-8")
    (candidate / "visible.txt").write_text("CANDIDATE_VISIBLE", encoding="utf-8")

    real_source = isolation._mount_source
    monkeypatch.setattr(
        isolation, "_mount_source",
        lambda path: ("/dev/sda", "ext4") if Path(path) == private.resolve()
        else real_source(path))
    proof = SandboxIsolationPolicy().prove_candidate_denied(private, [candidate])
    assert not proof.ok
    assert "mount point" in proof.reason


@pytest.mark.parametrize("candidate_root", (Path("/proc"), Path("/sys")))
def test_host_pseudo_filesystem_candidate_roots_are_refused(candidate_root, tmp_path):
    """Never bind host process or system pseudo-filesystems as a contestant."""
    private = tmp_path / "private-observer"
    private.mkdir()
    proof = SandboxIsolationPolicy().prove_candidate_denied(private, [candidate_root])
    assert not proof.ok
    assert "unsupported candidate workspace under host pseudo-filesystem" in proof.reason


def test_server_sandbox_launches_with_private_hidden(tmp_path):
    """The real launcher prefix runs and hides the private tree from the server."""
    import subprocess

    from tools.contest.isolation import SandboxIsolationPolicy, server_sandbox

    policy = SandboxIsolationPolicy.discover()
    if not policy.runtime_supported():
        pytest.skip("bubblewrap cannot create a user namespace on this host "
                    "(unsupported runtime prerequisite)")

    private = tmp_path / "private-observer"
    workspace = tmp_path / "candidate"
    private.mkdir()
    workspace.mkdir()
    (private / "hidden.txt").write_text("PRIVATE_CANARY_6f7a", encoding="utf-8")
    (workspace / "visible.txt").write_text("CANDIDATE_VISIBLE", encoding="utf-8")
    binary = tmp_path / "bin" / "kilo"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)

    prefix, updates = server_sandbox(
        str(binary), str(private), [str(workspace)], str(tmp_path / "out"))
    assert Path(updates["HOME"]).resolve() == (tmp_path / "out").resolve() / ".isolation-home"
    check = (
        "import os, sys\n"
        f"private = {str(private)!r}\n"
        f"workspace = {str(workspace)!r}\n"
        "assert not os.path.exists(private), 'private tree visible to the server'\n"
        "assert open(workspace + '/visible.txt').read() == 'CANDIDATE_VISIBLE'\n"
        "print('SERVER_BOUNDARY_OK')\n"
    )
    result = subprocess.run(prefix + ["/usr/bin/python3", "-c", check],
                           capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "SERVER_BOUNDARY_OK" in result.stdout


def test_attached_server_refused_when_isolation_required(tmp_path, monkeypatch):
    """An external/attached server cannot be presented as the isolated entrant."""
    from tools.contest import cli
    from tools.contest.kilo_client import KiloServerError

    monkeypatch.setenv("CONTEST_ISOLATION_SANDBOX", "{}")

    def forbidden(*args, **kwargs):
        raise AssertionError("no server may be spawned or attached after a refusal")

    monkeypatch.setattr(cli.KiloServer, "spawn", staticmethod(forbidden))
    monkeypatch.setattr(cli.KiloServer, "attach", staticmethod(forbidden))
    config = SimpleNamespace(server="http://127.0.0.1:1")
    with pytest.raises(KiloServerError, match="attached kilo serve"):
        cli._start_server(config, tmp_path)


# Refusal cases from the ticket: overlap, missing runtime, ineffective
# adapter, stale/changed proof and a private mount point.


# Refusal cases from the ticket: overlap, missing runtime, ineffective
# adapter, stale/changed proof and a private mount point.
def _refusal_fixtures(tmp_path: Path):
    private = tmp_path / "private-observer"
    candidate = tmp_path / "candidate"
    private.mkdir()
    candidate.mkdir()
    (private / "hidden.txt").write_text("PRIVATE_CANARY_6f7a", encoding="utf-8")
    (candidate / "visible.txt").write_text("CANDIDATE_VISIBLE", encoding="utf-8")
    (candidate / "escape").symlink_to(private, target_is_directory=True)
    return private, candidate


def test_overlap_is_refused_in_both_directions(tmp_path):
    private, candidate = _refusal_fixtures(tmp_path)
    policy = SandboxIsolationPolicy.discover()
    # private inside the candidate
    proof = policy.prove_candidate_denied(candidate / "private", [candidate])
    assert not proof.ok
    assert "overlap" in proof.reason
    # candidate inside the private directory
    proof = policy.prove_candidate_denied(private, [private / "candidate"])
    assert not proof.ok
    assert "overlap" in proof.reason


def test_missing_runtime_refuses_before_any_session(tmp_path, monkeypatch):
    from tools.contest import runner

    private, candidate = _refusal_fixtures(tmp_path)
    broken = SandboxIsolationPolicy()
    broken._bwrap = None
    monkeypatch.setattr(SandboxIsolationPolicy, "discover",
                        classmethod(lambda cls: broken))
    monkeypatch.setattr(runner, "Policy", lambda config: object())
    monkeypatch.setattr(runner, "_plan", lambda *args, **kwargs: [])
    calls = []

    def make_backend(workspace):
        calls.append(workspace)
        raise AssertionError("backend must not be created after a refusal")

    config = SimpleNamespace(isolation_private_dir=str(private), max_parallel=1)
    workspace = SimpleNamespace(path=str(candidate), base_sha="0" * 40)
    with pytest.raises(BlackboxIsolationError):
        runner.run_leg(config, 1, tmp_path / "ticket.md", [workspace],
                       make_backend=make_backend, out_dir=tmp_path / "out")
    assert calls == []


def test_ineffective_adapter_cannot_authorize(tmp_path, monkeypatch):
    """A custom adapter that claims success never replaces the measurement."""
    from tools.contest import runner

    private, candidate = _refusal_fixtures(tmp_path)
    lying = SandboxIsolationPolicy()

    class Ineffective:
        def prove_candidate_denied(self, private_dir, candidate_paths):
            return True, "adapter says isolated"

    monkeypatch.setattr(runner, "Policy", lambda config: object())
    monkeypatch.setattr(runner, "_plan", lambda *args, **kwargs: [])
    calls = []

    def make_backend(workspace):
        calls.append(workspace)
        raise AssertionError("backend must not be created after a refusal")

    # The private tree is inside the candidate, so the built-in measurement
    # refuses on overlap even though the injected adapter claims success.
    config = SimpleNamespace(isolation_private_dir=str(candidate / "private"),
                             isolation_policy=Ineffective(), max_parallel=1)
    (candidate / "private").mkdir()
    workspace = SimpleNamespace(path=str(candidate), base_sha="0" * 40)
    with pytest.raises(BlackboxIsolationError):
        runner.run_leg(config, 1, tmp_path / "ticket.md", [workspace],
                       make_backend=make_backend, out_dir=tmp_path / "out")
    assert calls == []


def test_stale_or_changed_proof_is_refused(tmp_path):
    from tools.contest.isolation import _fingerprint
    import time

    private, candidate = _refusal_fixtures(tmp_path)
    proof = SandboxIsolationPolicy(proof_ttl=600).verify(
        IsolationProof(ok=True, reason="manual", fingerprint=_fingerprint(
            private, [candidate]), checked_at=time.time()),
        private_dir=private, candidate_paths=[candidate])
    assert proof.ok
    # Change a candidate path after the proof: the fingerprint no longer matches.
    (candidate / "visible.txt").write_text("changed", encoding="utf-8")
    checked = SandboxIsolationPolicy().verify(
        proof, private_dir=private, candidate_paths=[candidate])
    assert not checked.ok
    assert "fingerprint changed" in checked.reason


def test_private_is_a_mount_is_refused(tmp_path, monkeypatch):
    from tools.contest import isolation
    import time

    private, candidate = _refusal_fixtures(tmp_path)
    real_source = isolation._mount_source(private)
    # Make the private directory look like a mount point for both the proof and
    # the verification so the fingerprint matches and only the mount rule refuses.
    monkeypatch.setattr(isolation, "_mount_source",
                        lambda path: ("/dev/sda", "ext4") if path == private else real_source)
    fingerprint = isolation._fingerprint(private, [candidate])
    proof = IsolationProof(ok=True, reason="manual", fingerprint=fingerprint,
                          checked_at=time.time())
    checked = SandboxIsolationPolicy().verify(
        proof, private_dir=private, candidate_paths=[candidate])
    assert not checked.ok
    assert "mount point" in checked.reason


def test_positive_proof_still_requires_both_sides(tmp_path):
    private, candidate = _refusal_fixtures(tmp_path)
    policy = SandboxIsolationPolicy.discover()
    if not policy.runtime_supported():
        pytest.skip("bubblewrap cannot create a user namespace on this host "
                    "(unsupported runtime prerequisite)")
    proof = policy.prove_candidate_denied(private, [candidate])
    assert proof.ok
    assert proof.private_denied
    assert proof.candidate_workspace_readable
    assert proof.symlink_escape_denied
    assert proof.parent_traversal_denied
    assert proof.proc_exposure_denied


@pytest.mark.parametrize("candidate", ["/proc", "/proc/self", "/sys", "/sys/devices"])
def test_host_pseudo_filesystem_candidate_refuses_before_tree_walk(candidate, tmp_path, monkeypatch):
    """Never fingerprint or recursively scan host /proc or /sys as a candidate."""
    from tools.contest import isolation

    private = tmp_path / "private"
    private.mkdir()
    policy = SandboxIsolationPolicy()

    def forbidden(*args, **kwargs):
        raise AssertionError("refusal must happen before filesystem tree traversal")

    monkeypatch.setattr(isolation, "_fingerprint", forbidden)
    proof = policy.prove_candidate_denied(private, [candidate])

    assert not proof.ok
    assert "unsupported candidate workspace under host pseudo-filesystem" in proof.reason
