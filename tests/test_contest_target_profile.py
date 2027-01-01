"""tests/test_contest_target_profile.py — WORKFLOW-1: the target-owned contract.

The loader, its validation, placeholder expansion, the shared changed-file
selector and the explicit command execution. Every case runs against temp repos
and never this checkout; nothing calls a live provider.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.contest.runner import RoundState  # noqa: E402
from tools.contest.target_profile import (  # noqa: E402
    BUILTIN_DEFAULTS,
    LEGACY_DEFAULTS,
    TargetConfigError,
    TargetProfile,
    expand_command,
    load_target_profile,
    profile_sha256,
    run_command,
    run_profile_tests,
    select_changed_files,
    validate_profile,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} in {cwd} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path, profile: dict | None = None, *, name: str = "target") -> tuple[Path, str]:
    """A git repo with one base commit; *profile* written at that commit."""
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "wf1@example.com")
    _git(repo, "config", "user.name", "WF1")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_base.py").write_text("def test_base():\n    assert True\n",
                                                encoding="utf-8")
    if profile is not None:
        (repo / "contest-target.json").write_text(json.dumps(profile), encoding="utf-8")
    base = _commit(repo, "base")
    return repo, base


DEFAULT = {
    "version": 1,
    "test_roots": ["tests"],
    "cross_mode": "pytest",
    "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
    "selected_test_command": ["python3", "-m", "pytest", "{test_files}"],
}


def _write_profile(repo: Path, data: dict | str) -> None:
    text = data if isinstance(data, str) else json.dumps(data)
    (repo / "contest-target.json").write_text(text, encoding="utf-8")


def _branch_change(repo: Path, base: str, relative: str, text: str) -> str:
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return _commit(repo, "change")


# ── loading and identity ────────────────────────────────────────────────────


def test_loads_the_profile_blob_at_the_base_not_the_worktree(tmp_path):
    repo, base = _repo(tmp_path, DEFAULT)
    _write_profile(repo, {**DEFAULT, "test_roots": ["tests", "extra"]})
    _branch_change(repo, base, "tests/test_new.py", "def test_new():\n    assert True\n")
    # The candidate's copy now names a different root; the pinned base must not move.
    profile = load_target_profile(repo, base, external=True)
    assert profile.test_roots == ("tests",)
    assert profile.sha256 == profile_sha256(json.dumps(DEFAULT).encode())
    assert profile.target == str(repo.resolve())


def test_absent_profile_host_is_builtin_and_external_is_legacy(tmp_path):
    repo, base = _repo(tmp_path, None)
    warnings = []
    host = load_target_profile(repo, base, host_repo=repo, warn=warnings.append)
    assert host.mode == "BUILTIN_DEFAULTS"
    assert host.test_roots == ("tests", "tests_bugfix", ".smoke_tests", ".regression_tests")
    assert host.sha256 == profile_sha256(BUILTIN_DEFAULTS)
    assert warnings == []

    external = load_target_profile(repo, base, external=True, warn=warnings.append)
    assert external.mode == "LEGACY_DEFAULTS"
    assert external.sha256 == profile_sha256(LEGACY_DEFAULTS)
    assert any("LEGACY_DEFAULTS" in w for w in warnings)
    # The legacy defaults are the old four roots, still runnable.
    assert external.full_test_command == ("python3", "-m", "pytest", "{test_roots}")


def test_absent_external_profile_can_be_required(tmp_path):
    repo, base = _repo(tmp_path, None)
    with pytest.raises(TargetConfigError):
        load_target_profile(repo, base, external=True, require_profile=True)


def test_git_failure_is_not_absence(tmp_path):
    repo, base = _repo(tmp_path, None)
    with pytest.raises(TargetConfigError):
        load_target_profile(repo, "no-such-ref", external=True)


def test_malformed_profiles_are_refused_not_fallen_back(tmp_path):
    repo, base = _repo(tmp_path, None)
    bad = [
        "{not json",
        json.dumps({**DEFAULT, "version": 2}),
        json.dumps({k: v for k, v in DEFAULT.items() if k != "cross_mode"}),
        json.dumps({**DEFAULT, "test_file_required": 1}),
        json.dumps({**DEFAULT, "test_roots": []}),
        json.dumps({**DEFAULT, "test_roots": ["tests", "tests/"]}),
        json.dumps({**DEFAULT, "test_roots": ["/abs"]}),
        json.dumps({**DEFAULT, "test_roots": ["../tests"]}),
        json.dumps({**DEFAULT, "test_roots": ["a/../b"]}),
        json.dumps({**DEFAULT, "test_roots": ["C:\\tests"]}),
        json.dumps({**DEFAULT, "full_test_command": []}),
        json.dumps({**DEFAULT, "full_test_command": ["python3", "-m", "pytest", "{test_files}"]}),
        json.dumps({**DEFAULT, "full_test_command": ["python3", "-m", "pytest", "x{test_roots}"]}),
        json.dumps({**DEFAULT, "full_test_command": ["python3", "-m", "pytest", "{bogus}"]}),
        json.dumps({**DEFAULT, "selected_test_command": ["python3", "-m", "pytest"]}),
        json.dumps({**DEFAULT, "selected_test_command": ["python3", "-m", "pytest", "{test_files}", "{test_files}"]}),
        json.dumps({k: v for k, v in DEFAULT.items() if k != "selected_test_command"}
                   | {"cross_mode": "command"}),  # selected required in command mode
        json.dumps({**DEFAULT, "cross_mode": "pytest",
                    "selected_test_command": ["myrunner", "{test_files}"]}),
        json.dumps({**DEFAULT, "test_roots": "tests"}),
        json.dumps({**DEFAULT, "test_file_required": "true"}),
        json.dumps({**DEFAULT, "version": True}),
        json.dumps({**DEFAULT, "version": 1.0}),
    ]
    for index, data in enumerate(bad):
        _write_profile(repo, data)
        # Commit it: the loader reads the pinned base, so an uncommitted candidate
        # copy must not be the profile being refused.
        current = _commit(repo, f"bad profile {index}")
        with pytest.raises(TargetConfigError):
            load_target_profile(repo, current, external=True)


def test_pytest_selected_default_is_used_when_omitted(tmp_path):
    repo, base = _repo(tmp_path, {k: v for k, v in DEFAULT.items()
                                 if k != "selected_test_command"})
    profile = load_target_profile(repo, base, external=True)
    assert profile.selected_test_command is None
    assert profile.selected() == ("python3", "-m", "pytest", "{test_files}")


def test_command_mode_accepts_a_pytest_command_and_a_plain_one(tmp_path):
    repo, _base = _repo(tmp_path, None)
    for selected in (["python3", "-m", "pytest", "{test_files}"],
                    ["./run_spec.sh", "{test_files}"]):
        _write_profile(repo, {
            "version": 1, "test_roots": ["spec"], "cross_mode": "command",
            "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
            "selected_test_command": selected,
        })
        base = _commit(repo, "profile")
        profile = load_target_profile(repo, base, external=True)
        assert profile.cross_mode == "command"
        assert profile.selected() == tuple(selected)


def test_pytest_mode_rejects_a_non_pytest_selected_command(tmp_path):
    repo, _base = _repo(tmp_path, None)
    _write_profile(repo, {
        "version": 1, "test_roots": ["tests"], "cross_mode": "pytest",
        "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
        "selected_test_command": ["./run_tests.sh", "{test_files}"],
    })
    base = _commit(repo, "profile")
    with pytest.raises(TargetConfigError):
        load_target_profile(repo, base, external=True)


def test_validate_profile_rebuilds_defaults_and_rejects_bad_roots():
    profile = TargetProfile(
        version=1, test_roots=("tests",), cross_mode="pytest",
        full_test_command=("python3", "-m", "pytest", "{test_roots}"),
        selected_test_command=None, test_file_required=True)
    assert validate_profile(profile).selected() == ("python3", "-m", "pytest", "{test_files}")
    with pytest.raises(TargetConfigError):
        validate_profile(TargetProfile(
            version=1, test_roots=("tests", "../tests"), cross_mode="pytest",
            full_test_command=("true",), selected_test_command=("true", "{test_files}")))


# ── placeholders and expansion ──────────────────────────────────────────────


def test_expand_command_handles_spaces_and_lists():
    repo = Path("/tmp/space dir/repo")
    files = ["tests/test a.py", "spec/a_b.json"]
    assert expand_command(["prog", "{repo}", "{test_roots}", "{test_files}"],
                          repo, ("tests", "spec"), files) == [
        "prog", str(repo.resolve()), "tests", "spec",
        "tests/test a.py", "spec/a_b.json"]


def test_expand_command_rejects_bad_placeholders():
    with pytest.raises(TargetConfigError):
        expand_command(["prog", "x{test_roots}"], "/tmp", ("tests",))
    with pytest.raises(TargetConfigError):
        expand_command(["prog", "{bogus}"], "/tmp", ("tests",))
    with pytest.raises(TargetConfigError):
        expand_command(["prog", "{repo}x"], "/tmp", ("tests",))
    with pytest.raises(TargetConfigError):
        expand_command(["prog", "{test_roots"], "/tmp", ("tests",))


def test_normalize_root_trailing_separators_and_duplicates():
    from tools.contest.target_profile import _normalize_root
    assert _normalize_root("tests//") == "tests"
    assert _normalize_root("tests\\") == "tests"
    with pytest.raises(TargetConfigError):
        _normalize_root(".")
    with pytest.raises(TargetConfigError):
        _normalize_root("")
    with pytest.raises(TargetConfigError):
        _normalize_root("../tests")
    with pytest.raises(TargetConfigError):
        _normalize_root("a/../../b")


# ── the shared changed-file selector ────────────────────────────────────────


def _worktree(repo: Path, base: str) -> tuple[Path, str]:
    wt = repo.parent / (repo.name + "-wt")
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "wf1/wt", str(wt), base],
                   check=True)
    return wt, _git(wt, "rev-parse", "HEAD")


def test_selector_counts_any_extension_present_and_excludes_deletions(tmp_path):
    repo, base = _repo(tmp_path, DEFAULT)
    wt, head = _worktree(repo, base)
    (wt / "tests" / "new.py").write_text("def test_new():\n    assert True\n", encoding="utf-8")
    (wt / "tests" / "data.json").write_text("{}", encoding="utf-8")
    (wt / "tests" / "deleted.py").write_text("x", encoding="utf-8")
    (wt / "tests" / "deleted.py").unlink()
    (wt / "tools").mkdir()
    (wt / "tools" / "keep.txt").write_text("x", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "change")
    files = select_changed_files(wt, base, ("tests",), head=False)
    assert files == ["tests/data.json", "tests/new.py"] or set(files) == {"tests/data.json", "tests/new.py"}
    # Deleted files are excluded; a file outside the roots never appears.
    assert "tests/deleted.py" not in files
    assert "tools/keep.txt" not in files


def test_selector_head_diff_is_pinned_and_ignores_uncommitted_files(tmp_path):
    repo, base = _repo(tmp_path, DEFAULT)
    wt, _ = _worktree(repo, base)
    (wt / "tests" / "committed.py").write_text("x", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "commit")
    (wt / "tests" / "dirty.py").write_text("x", encoding="utf-8")
    assert select_changed_files(wt, base, ("tests",), head=True) == ["tests/committed.py"]
    assert set(select_changed_files(wt, base, ("tests",), head=False)) == {
        "tests/committed.py", "tests/dirty.py"}


def test_selector_rejects_escaping_symlinks(tmp_path):
    repo, base = _repo(tmp_path, DEFAULT)
    wt, _ = _worktree(repo, base)
    outside = tmp_path / "outside_test.py"
    outside.write_text("def test_outside():\n    assert True\n", encoding="utf-8")
    (wt / "tests" / "link.py").symlink_to(outside)
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "symlink")
    assert "tests/link.py" not in select_changed_files(wt, base, ("tests",), head=False)


def test_selector_preserves_repo_local_single_hop_tier_links(tmp_path):
    repo, base = _repo(tmp_path, DEFAULT)
    wt, _ = _worktree(repo, base)
    tier = wt / ".smoke_tests"
    tier.mkdir()
    (tier / "tier.py").symlink_to("../tests/test_base.py")
    (tier / "nested.py").symlink_to("tier.py")
    (tier / "broken.py").symlink_to("../tests/missing.py")
    assert set(select_changed_files(wt, base, (".smoke_tests",), head=False)) == {
        ".smoke_tests/tier.py"}
    _git(wt, "add", ".smoke_tests/tier.py")
    _git(wt, "commit", "-q", "-m", "tier link")
    assert set(select_changed_files(wt, base, (".smoke_tests",), head=True)) == {
        ".smoke_tests/tier.py"}
    _git(wt, "add", ".smoke_tests/nested.py")
    _git(wt, "commit", "-q", "-m", "nested link")
    assert set(select_changed_files(wt, base, (".smoke_tests",), head=False)) == {
        ".smoke_tests/tier.py"}
    with pytest.raises(TargetConfigError):
        select_changed_files(wt, base, (".smoke_tests",), head=True)
    _git(wt, "add", ".smoke_tests/broken.py")
    _git(wt, "commit", "-q", "-m", "broken link")
    with pytest.raises(TargetConfigError):
        select_changed_files(wt, base, (".smoke_tests",), head=True)


# ── explicit command execution ──────────────────────────────────────────────


def test_run_command_statuses(tmp_path):
    good = tmp_path / "good"
    good.mkdir()
    ok = run_command([sys.executable, "-c", "import sys; sys.exit(0)"], good)
    assert ok.status == "PASS" and ok.exit_code == 0 and ok.passed
    bad = run_command([sys.executable, "-c", "import sys; sys.exit(3)"], good)
    assert bad.status == "FAIL" and bad.exit_code == 3
    missing = run_command(["/no/such/probe", "arg"], good)
    assert missing.status == "SPAWN_ERROR" and not missing.passed
    empty = run_command([], good)
    assert empty.status == "NOT RUN" and not empty.passed
    # A timeout is TIMEOUT and never a pass; the process group is gone.
    started = time.monotonic()
    timed = run_command([sys.executable, "-c", "import time; time.sleep(30)"], good,
                        budget_sec=0.5)
    assert timed.status == "TIMEOUT" and not timed.passed
    assert time.monotonic() - started < 10


def test_pytest_exit_five_is_not_a_pass(tmp_path):
    empty = tmp_path / "empty"
    (empty / "tests").mkdir(parents=True)
    (empty / "tests" / "test_empty.py").write_text("# no tests here\n", encoding="utf-8")
    profile = TargetProfile(
        version=1, test_roots=("tests",), cross_mode="pytest",
        full_test_command=("python3", "-m", "pytest", "{test_roots}"),
        selected_test_command=("python3", "-m", "pytest", "{test_files}"))
    result = run_profile_tests(empty, profile, timeout_sec=60,
                              files=["tests/test_empty.py"])
    assert result.status == "NOT RUN" and not result.passed
    assert "no tests collected" in result.error


def test_profile_full_command_runs_in_the_candidate_tree(tmp_path):
    repo, base = _repo(tmp_path, DEFAULT)
    profile = load_target_profile(repo, base, external=True)
    result = run_profile_tests(repo, profile, timeout_sec=120)
    assert result.status == "PASS"


def test_profile_pytest_command_uses_remote_runner_without_changing_json_argv(tmp_path):
    from tools.contest.target_profile import CommandResult

    profile = TargetProfile(
        version=1, test_roots=("tests", "tests_bugfix"), cross_mode="pytest",
        full_test_command=("python3", "-m", "pytest", "{test_roots}"),
        selected_test_command=("python3", "-m", "pytest", "{test_files}"),
    )
    calls = []

    def remote(argv, *, cwd, budget_sec):
        calls.append((argv, cwd, budget_sec))
        return CommandResult("PASS", 0, "4 passed", "", list(argv), 0.1)

    result = run_profile_tests(tmp_path, profile, budget_sec=45, pytest_runner=remote)

    assert result.status == "PASS"
    assert calls == [(["python3", "-m", "pytest", "tests", "tests_bugfix"],
                      tmp_path, 45)]


def test_profile_non_pytest_command_stays_local_with_remote_runner_configured(tmp_path):
    profile = TargetProfile(
        version=1, test_roots=("tests",), cross_mode="command",
        full_test_command=(sys.executable, "-c", "raise SystemExit(0)"),
        selected_test_command=(sys.executable, "-c", "raise SystemExit(0)", "{test_files}"),
    )
    def forbidden_remote(*args, **kwargs):
        raise AssertionError("non-pytest profile command was sent to remote pytest")

    result = run_profile_tests(tmp_path, profile, pytest_runner=forbidden_remote)

    assert result.status == "PASS"


def test_profile_pytest_runner_disabled_falls_back_to_local_argv(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_local.py").write_text(
        "def test_local():\n    assert True\n", encoding="utf-8")
    profile = TargetProfile(
        version=1, test_roots=("tests",), cross_mode="pytest",
        full_test_command=(sys.executable, "-m", "pytest", "{test_roots}"),
        selected_test_command=(sys.executable, "-m", "pytest", "{test_files}"),
    )

    result = run_profile_tests(
        tmp_path, profile,
        pytest_runner=lambda argv, *, cwd, budget_sec: None)

    assert result.status == "PASS"


def test_in_tree_symlink_tier_link_counts_through_its_referent(tmp_path):
    from tools.contest.gates import judge_worktree

    repo, base = _repo(tmp_path, DEFAULT)
    wt, _head = _worktree(repo, base)
    (wt / "tests" / "real.py").write_text("def test_real():\n    assert True\n", encoding="utf-8")
    (wt / "tests" / "tier_link.py").symlink_to("real.py")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "in-tree tier link")
    files = select_changed_files(wt, base, ("tests",), head=True)
    assert "tests/tier_link.py" in files

    profile = load_target_profile(repo, base, external=True)
    row = judge_worktree("a", str(wt), base, ["tools/auto/probe.py"], False, profile=profile)
    assert row["test_files"] >= 2  # the regular file and the logical link path
    assert row["test_funcs"] >= 1  # the referent's test, not the link text

    # An escaping link is not followed and is not counted.
    outside = tmp_path / "outside.py"
    outside.write_text("def test_outside():\n    assert True\n", encoding="utf-8")
    (wt / "tests" / "bad_link.py").symlink_to(outside)
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "escaping link")

    with pytest.raises(TargetConfigError, match="escaping"):
        select_changed_files(wt, base, ("tests",), head=True)


def test_verbose_command_does_not_deadlock_on_full_pipes(tmp_path):
    result = run_command([sys.executable, "-c", "print('x' * 1000000)"], tmp_path, budget_sec=5)
    assert result.passed and len(result.stdout) == 1000001


@pytest.mark.parametrize("change", [
    {"selected_test_command": None},
    {"full_test_command": ["{repo}"]},
    {"full_test_command": ["python3", "{unclosed"]},
    {"selected_test_command": ["pytest-fake", "{test_files}"]},
])
def test_bad_command_is_rejected_at_load(tmp_path, change):
    repo, base = _repo(tmp_path, {**DEFAULT, **change})
    with pytest.raises(TargetConfigError):
        load_target_profile(repo, base)
