"""Regressions introduced by the FIX-335 / round 186 hardening commits."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests import test_contest_cli as clit
from tests import test_contest_runner as runt
from tests.test_contest_cli import sandbox, spawn_holder  # noqa: F401
from tools.contest import isolation, runner

pytestmark = pytest.mark.xdist_group(name="port_bound_http_servers")


@pytest.mark.parametrize("collect_ignored", [True, False])
def test_deadline_commit_keeps_the_agents_work_next_to_collect(
        tmp_path, collect_ignored):
    """`git add -A -- :!.collect` fails outright when .collect/ is ignored."""
    sb = runt.Sandbox(tmp_path)
    ws = sb.ws("agent-a")
    if collect_ignored:
        exclude = Path(runt._git(ws.path, "rev-parse", "--git-path", "info/exclude"))
        exclude = exclude if exclude.is_absolute() else ws.path / exclude
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as handle:
            handle.write("\n.collect/\n")
    (ws.path / ".collect").mkdir()
    (ws.path / ".collect" / "MODULE_MAP.md").write_text("# map\n", encoding="utf-8")
    runt.work_edit_no_commit(str(ws.path), "")

    sha = runner._deadline_commit(ws, reason="session.error", ticket=sb.ticket_path)

    assert sha, "the unfinished work was not committed"
    changed = set(runt._git(ws.path, "show", "--name-only", "--pretty=", sha).split())
    assert changed == {"pkg/thing.py"}


def test_resume_accepts_the_rounds_own_worktree_workspaces(
        sandbox, capsys, spawn_holder, monkeypatch):  # noqa: F811
    """`workspace_kind = worktree` is supported; --resume must not refuse it."""
    monkeypatch.setenv("CONTEST_GATE_API_KEY", "unset-for-the-test")
    ini = sandbox.repo / "contest.ini"
    ini.write_text(ini.read_text(encoding="utf-8").replace(
        "[contest]\n", "[contest]\nworkspace_kind = worktree\n"), encoding="utf-8")
    config = sandbox.config(workspace_kind="worktree")
    prepared = {ws.agent: ws for ws in
                clit.prepare_round(sandbox.repo, config, clit.ROUND, "HEAD")}
    assert {ws.kind for ws in prepared.values()} == {"worktree"}
    specs = {spec.name: spec for spec in config.agents}
    prior = clit.RoundState(
        round_no=clit.ROUND, ticket=clit.TICKET_01, base_sha=sandbox.base,
        started_at=1.0,
        agents=[clit.AgentRun(agent=specs[name], workspace=ws,
                              state=clit.AgentState.WAITING, session_id="gone")
                for name, ws in prepared.items()])
    clit._write(sandbox.out() / "state.json", json.dumps(prior.to_dict()))

    code, _ = clit.run_fake(
        sandbox,
        {"turns": [{"on_prompt": clit.work_ready, "events": ["busy", "idle"]}]},
        ["--ticket", "1", "--no-gate", "--no-tests", "--resume"], spawn_holder)

    assert code == 0, capsys.readouterr().err


@pytest.mark.parametrize("provider", [
    {"options": {"apiKey": "sk-test"}},
    {"options": {"apiKey": "sk-test"}, "models": {"some-other-model": {}}},
], ids=["no-model-list", "other-models-listed"])
def test_isolated_kilo_keeps_a_rostered_providers_settings(
        tmp_path, monkeypatch, provider):
    """Built-in models need no `models` entry, but they still need the key."""
    config_dir = tmp_path / "host" / ".config" / "kilo"
    config_dir.mkdir(parents=True)
    (config_dir / "kilo.json").write_text(json.dumps({"provider": {
        "openrouter": provider, "unrelated": {"options": {"apiKey": "no"}},
    }}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "host"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    home = tmp_path / "isolated"

    isolation._stage_kilo_roster(home, {"CONTEST_KILO_MODELS": json.dumps(
        {"openrouter": ["built-in-model"]})})

    staged = json.loads((home / ".config" / "kilo" / "kilo.jsonc").read_text())
    assert set(staged["provider"]) == {"openrouter"}
    assert staged["provider"]["openrouter"]["options"] == {"apiKey": "sk-test"}
