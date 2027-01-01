"""Regression coverage for the Kilo profile hidden by contestant isolation."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.contest import isolation


def test_server_sandbox_stages_only_the_round_kilo_profile(tmp_path, monkeypatch):
    """The isolated Kilo server needs its roster, but not unrelated credentials."""
    source = tmp_path / "host"
    config_dir = source / "config"
    data_dir = source / "data"
    kilo_config = config_dir / "kilo" / "kilo.jsonc"
    kilo_auth = data_dir / "kilo" / "auth.json"
    kilo_config.parent.mkdir(parents=True)
    kilo_auth.parent.mkdir(parents=True)
    kilo_config.write_text(json.dumps({
        "mcp": {"other": {"environment": {"TOKEN": "unrelated-secret"}}},
        "plugin": ["unrelated-plugin"],
        "permission": {"edit": "ask"},
        "provider": {
            "round-provider": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Round Provider",
                "options": {"baseURL": "https://provider.invalid/v1"},
                "models": {
                    "round-model": {"name": "Round Model"},
                    "unused-model": {"name": "Unrelated Model"},
                },
            },
            "unrelated-provider": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Unrelated Provider",
                "options": {"baseURL": "https://unused.invalid/v1"},
                "models": {"unused": {"name": "Unused"}},
            },
        }
    }), encoding="utf-8")
    kilo_auth.write_text(json.dumps({
        "round-provider": {"type": "api", "key": "test-round-key"},
        "unrelated-provider": {"type": "api", "key": "test-unrelated-key"},
    }), encoding="utf-8")
    monkeypatch.setenv("HOME", str(source))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_dir))

    binary = tmp_path / "kilo"
    binary.write_text("stub", encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    out = tmp_path / "round-out"
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "runtime_supported",
                        lambda self: True)
    monkeypatch.setattr(isolation.SandboxIsolationPolicy, "prepare_prefix",
                        lambda self, *args, **kwargs: (["bwrap", "--prefix"], object()))

    _argv, updates = isolation.server_sandbox(
        str(binary), str(private), [str(workspace)], str(out),
        extra_env={
            "CONTEST_KILO_MODELS": json.dumps(
                {"round-provider": ["round-model", "overlay-model"]}),
            "KILO_CONFIG_CONTENT": json.dumps({"provider": {
                "round-provider": {"models": {
                    "overlay-model": {"name": "Overlay Model"},
                }},
                "unrelated-overlay": {"models": {
                    "unused": {"name": "Unused"},
                }},
            }}),
        },
    )

    isolated = out / ".isolation-home"
    config_path = isolated / ".config" / "kilo" / "kilo.jsonc"
    auth_path = isolated / ".local" / "share" / "kilo" / "auth.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    auth = json.loads(auth_path.read_text(encoding="utf-8"))
    assert "unrelated-secret" not in config_path.read_text(encoding="utf-8")
    assert "plugin" not in config
    assert config["permission"] == {"edit": "ask"}
    assert set(config["provider"]) == {"round-provider"}
    assert set(config["provider"]["round-provider"]["models"]) == {
        "round-model", "overlay-model"}
    assert set(auth) == {"round-provider"}
    assert auth["round-provider"]["key"] == "test-round-key"
    assert not (isolated / ".local" / "share" / "kilo" / "kilo.db").exists()
    assert os.stat(auth_path).st_mode & 0o777 == 0o600
    assert "KILO_CONFIG_CONTENT" not in updates
    assert "CONTEST_KILO_MODELS" not in updates


def test_isolated_kilo_preflight_rejects_missing_roster_before_prompts(tmp_path, monkeypatch):
    """An isolated server that lost its provider profile cannot start a round."""
    from tools.contest import cli
    from tools.contest.kilo_client import KiloServerError
    from tools.contest.roster import AgentSpec

    class Server:
        closed = False

        def close(self):
            self.closed = True

    server = Server()
    monkeypatch.setattr(cli, "drop_stale_kilo_file", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_start_server", lambda *a, **k: server)

    class Client:
        def __init__(self, _server, _directory):
            pass

        def providers(self):
            return {"all": [], "connected": []}

    monkeypatch.setattr(cli, "KiloClient", Client)
    config = SimpleNamespace(
        backend="kilo",
        agents=(AgentSpec("one", "missing-provider", "missing-model"),),
        kilo_bin="kilo",
    )
    with pytest.raises(KiloServerError, match="no agent prompt was sent"):
        cli._make_backends(
            config, tmp_path / "round",
            env={"CONTEST_ISOLATION_SANDBOX": "{}"},
            workspaces=(),
        )
    assert server.closed


def test_isolated_kilo_does_not_inherit_the_unfiltered_config_overlay(tmp_path, monkeypatch):
    """The staged profile replaces the overlay before Kilo child tools inherit env."""
    from tools.contest import isolation, kilo_client

    captured = {}

    class Process:
        stopped = False

        def poll(self):
            return 0 if self.stopped else None

        def terminate(self):
            self.stopped = True

    process = Process()
    overlay = '{"provider":{"round-provider":{"models":{"round-model":{}}}}}'
    staged = {}

    def popen(_command, **kwargs):
        captured.update(kwargs["env"])
        return process

    monkeypatch.setenv("KILO_CONFIG_CONTENT", overlay)
    monkeypatch.delenv("CONTEST_KILO_MODELS", raising=False)
    monkeypatch.setattr(kilo_client, "_free_port", lambda: 41234)
    monkeypatch.setattr(kilo_client.subprocess, "Popen", popen)
    monkeypatch.setattr(kilo_client, "_http_status", lambda *_a, **_k: 200)
    def stage(*_a, **kwargs):
        staged.update(kwargs.get("extra_env") or {})
        return [], {"HOME": str(tmp_path / "isolated-home")}

    monkeypatch.setattr(isolation, "server_sandbox", stage)

    server = kilo_client.KiloServer.spawn(
        str(tmp_path / "kilo"), log_path=str(tmp_path / "serve.log"),
        env={
            "CONTEST_ISOLATION_SANDBOX": json.dumps({
                "private": str(tmp_path / "private"),
                "workspaces": [],
                "base_dir": str(tmp_path),
            }),
            "CONTEST_KILO_MODELS": '{"round-provider":["round-model"]}',
        },
    )
    try:
        assert captured["HOME"] == str(tmp_path / "isolated-home")
        assert staged["KILO_CONFIG_CONTENT"] == overlay
        forbidden = {"KILO_CONFIG_CONTENT", "CONTEST_KILO_MODELS",
                     "CONTEST_ISOLATION_SANDBOX"}
        assert not forbidden.intersection(captured)
    finally:
        server.close()


def test_isolated_kilo_home_is_forbidden_to_contestant_commands(tmp_path):
    """Kilo's private auth file is not a readable contestant path."""
    from tools.contest.policy import _forbidden_match
    from tools.contest.runner import _agent_forbidden_paths

    worktree = tmp_path / "rounds" / "one"
    worktree.mkdir(parents=True)
    home = tmp_path / "output" / ".isolation-home"
    secret = home / ".local" / "share" / "kilo" / "auth.json"
    secret.parent.mkdir(parents=True)

    forbidden = _agent_forbidden_paths(
        worktree, tmp_path / "output", isolation_active=True)

    assert _forbidden_match(secret, forbidden, worktree) == home.resolve()
