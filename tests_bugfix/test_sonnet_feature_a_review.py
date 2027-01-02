"""Regressions found reviewing feature-a."""

import subprocess
from types import SimpleNamespace
from dataclasses import replace

from tools.contest import interface_check as ic
from tools.contest import runner
from tools.contest.roster import load_roster
from tools.contest.target_profile import load_target_profile, run_profile_tests


def _repo(tmp_path, files):
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)
    return tmp_path


def test_legacy_defaults_skip_absent_test_roots(tmp_path):
    repo = _repo(tmp_path, {"tests/test_ok.py": "def test_ok():\n    pass\n"})
    result = run_profile_tests(repo, load_target_profile(repo, external=True), budget_sec=60)
    assert result.status == "PASS", result.stdout + result.stderr


def test_legacy_defaults_with_no_test_roots_is_not_run(tmp_path):
    # Must not collapse to a bare `pytest`, which would collect the whole tree.
    repo = _repo(tmp_path, {"test_elsewhere.py": "def test_ok():\n    pass\n"})
    result = run_profile_tests(repo, load_target_profile(repo, external=True), budget_sec=60)
    assert result.status == "NOT RUN"


def test_roster_path_survives_dataclass_replace(tmp_path):
    ini = tmp_path / "contest.ini"
    ini.write_text(
        "[contest]\nblackbox_review_llm_profile = rev\n"
        "[rev]\nprovider_id = p\nbase_url = http://review.invalid/v1\nmodel = m\napi_key = test-key\n"
        "[contest.agent.a]\nmodel = q/other\n",
        encoding="utf-8")
    roster = replace(load_roster(ini), max_parallel=1)
    assert ic.reviewer_identity(roster).provider_id == "p"


def test_deadline_commit_works_when_collect_is_gitignored(tmp_path):
    ws = _repo(tmp_path, {".gitignore": ".collect/\n", "code.py": "a = 1\n"})
    base = subprocess.check_output(["git", "-C", str(ws), "rev-parse", "HEAD"], text=True).strip()
    (ws / ".collect").mkdir()
    (ws / ".collect" / "MAP.md").write_text("navigation\n", encoding="utf-8")
    (ws / "code.py").write_text("a = 2\n", encoding="utf-8")
    sha = runner._deadline_commit(
        SimpleNamespace(path=ws, base_sha=base, agent="a"), reason="session.error")
    assert sha, "the agent's work was not committed"
    changed = subprocess.check_output(
        ["git", "-C", str(ws), "show", "--name-only", "--pretty=", sha], text=True).split()
    assert changed == ["code.py"]
