"""Regression: never recursively inspect host pseudo-filesystems as workspaces."""

from tools.contest import isolation


def test_proc_candidate_refuses_before_fingerprint(tmp_path, monkeypatch):
    private = tmp_path / "private"
    private.mkdir()

    def forbidden(*args, **kwargs):
        raise AssertionError("fingerprint must not walk /proc")

    monkeypatch.setattr(isolation, "_fingerprint", forbidden)
    proof = isolation.SandboxIsolationPolicy().prove_candidate_denied(private, ["/proc"])

    assert not proof.ok
    assert "unsupported candidate workspace" in proof.reason


def test_sys_child_candidate_refuses_before_fingerprint(tmp_path, monkeypatch):
    private = tmp_path / "private"
    private.mkdir()

    def forbidden(*args, **kwargs):
        raise AssertionError("fingerprint must not walk /sys")

    monkeypatch.setattr(isolation, "_fingerprint", forbidden)
    proof = isolation.SandboxIsolationPolicy().prove_candidate_denied(
        private, ["/sys/devices"])

    assert not proof.ok
    assert "unsupported candidate workspace" in proof.reason
