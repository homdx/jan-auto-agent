"""AR-1: the `arena <object> <verb>` skeleton, passthrough, exit codes and masking."""

from __future__ import annotations

import dataclasses

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tools.arena import cli, output

REPO_ROOT = Path(__file__).resolve().parent.parent


def _has_repo_git() -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True)
    except OSError:
        return False
    if proc.returncode != 0:
        return False
    try:
        return Path(proc.stdout.strip()).resolve() == REPO_ROOT.resolve()
    except OSError:
        return False


requires_repo_git = pytest.mark.skipif(
    not _has_repo_git(), reason="requires the checkout's .git metadata")


def test_help_lists_objects_and_object_help_exits_zero(capsys):
    assert cli.main(["--help"]) == 0
    out = capsys.readouterr().out
    for name in ("profile", "issue", "run", "entry"):
        assert name in out
    assert cli.main(["issue", "--help"]) == 0


def test_unknown_object_is_one_stderr_line_exit_two(capsys):
    assert cli.main(["bogus"]) == 2
    err = capsys.readouterr().err
    lines = err.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("arena:")
    assert "usage:" not in err


@pytest.mark.parametrize(
    "argv", [[], ["issue"], ["-o", "xml", "issue", "list"], ["--bogus", "run", "list"]]
)
def test_missing_or_malformed_arguments_are_one_line_usage_errors(argv, capsys):
    # Missing object or verb, bad --output, unknown global flag: all are usage errors (one-line message, exit 2), never a help page with exit 0.
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and err.startswith("arena: ")
    assert "usage:" not in err


def test_unimplemented_verb_names_its_ticket(capsys, monkeypatch):
    """Every real verb has a handler now, so the placeholder path is a fake verb."""
    verbs = dict(cli.OBJECTS["entry"].verbs)
    verbs["judge"] = cli.Verb("judge", "AR-65")
    monkeypatch.setitem(cli.OBJECTS, "entry", cli.Object("entry", verbs))
    assert cli.main(["entry", "judge"]) == 2
    assert capsys.readouterr().err.strip() == (
        "arena: entry judge is not implemented yet (AR-65)"
    )


def test_ar8_verbs_parse_their_own_arguments(monkeypatch):
    """AR-8: `entry merge` and `issue land` are handlers, not placeholders."""
    seen = []

    def capture(args):
        seen.append(args)
        return 0

    entry = cli.Object("entry", dict(cli.OBJECTS["entry"].verbs))
    issue = cli.Object("issue", dict(cli.OBJECTS["issue"].verbs))
    # Fresh Verb objects: dict copies share them with cli.OBJECTS, so `.handler = capture` outlived monkeypatch and later `issue land` calls returned 0 and committed nothing.
    entry.verbs["merge"] = dataclasses.replace(entry.verbs["merge"], handler=capture)
    issue.verbs["land"] = dataclasses.replace(issue.verbs["land"], handler=capture)
    monkeypatch.setitem(cli.OBJECTS, "entry", entry)
    monkeypatch.setitem(cli.OBJECTS, "issue", issue)

    assert cli.main(["entry", "merge", "195", "glm-4-7",
                     "--uncommitted", "--squash"]) == 0
    assert (seen[0].number, seen[0].agent) == ("195", "glm-4-7")
    assert seen[0].uncommitted and seen[0].squash and seen[0].passthrough == []

    assert cli.main(["issue", "land", "195", "-m", "done", "--score", "19/19",
                     "--note", "twice", "--", "src/x.py"]) == 0
    assert seen[1].number == "195" and seen[1].message == "done"
    assert seen[1].score == "19/19" and seen[1].note == "twice"
    assert seen[1].passthrough == ["src/x.py"]
    assert not seen[0].yes and not seen[1].yes


def test_passthrough_after_double_dash_is_kept_verbatim(monkeypatch):
    seen = []

    def add_arguments(p):
        p.add_argument("ticket", type=int)

    def handler(args):
        seen.append((args.ticket, args.passthrough))
        return 0

    verbs = dict(cli.OBJECTS["run"].verbs)
    verbs["start"] = cli.Verb("start", "AR-3", add_arguments, handler)
    monkeypatch.setitem(cli.OBJECTS, "run", cli.Object("rounds", verbs))

    assert cli.main(["run", "start", "5", "--", "--no-gate", "--max-parallel", "4"]) == 0
    assert cli.main(["run", "start", "5"]) == 0
    assert seen == [(5, ["--no-gate", "--max-parallel", "4"]), (5, [])]


def test_fake_verb_handler_gets_the_global_flags_and_their_defaults(monkeypatch):
    # From sensenova-6-7-var1's entry: globals reach the verb handler, and only the first standalone `--` splits; a later one is passed verbatim.
    seen = []

    def add_arguments(p):
        p.add_argument("ticket")

    def handler(args):
        seen.append((args.profile, args.output, args.yes, args.passthrough))
        return 0

    verbs = dict(cli.OBJECTS["run"].verbs)
    verbs["start"] = cli.Verb("start", "AR-3", add_arguments, handler)
    monkeypatch.setitem(cli.OBJECTS, "run", cli.Object("rounds", verbs))

    assert cli.main(["-p", "p1", "-o", "json", "-y", "run", "start", "5",
                     "--", "-x", "--", "a b"]) == 0
    assert cli.main(["run", "start", "5"]) == 0
    assert seen == [("p1", "json", True, ["-x", "--", "a b"]),
                    (None, "table", False, [])]


def test_usage_error_does_not_echo_a_secret(capsys):
    assert cli.main(["--api_key=sekrit42", "issue", "list"]) == 2
    captured = capsys.readouterr()
    assert "sekrit42" not in captured.out + captured.err


def test_refuse_keeps_a_multiline_message_on_one_line(capsys):
    assert output.refuse("first\nsecond token=xyz") == 2
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and err.startswith("arena: ")
    assert "xyz" not in err


def test_mask_whole_words_recursive_without_mutating():
    data = {
        "api_key": "k1",
        "API_KEY": "k2",
        "apiKey": "k3",
        "gate_token": "t",
        "client-secret": "s",
        "model": "m",
        "base_url": "https://host/v1",
        "tokens": 1234,
        "max_tokens": 10,
        "monkey": "banana",
        "nested": {"password": "p", "ok": "v"},
        "items": [{"token": "x"}, "plain"],
    }
    masked = output.mask(data)
    for k in ("api_key", "API_KEY", "apiKey", "gate_token", "client-secret"):
        assert masked[k] == "***"
    assert masked["nested"] == {"password": "***", "ok": "v"}
    assert masked["items"] == [{"token": "***"}, "plain"]
    assert masked["model"] == "m"
    assert masked["base_url"] == "https://host/v1"
    assert masked["tokens"] == 1234
    assert masked["max_tokens"] == 10
    assert masked["monkey"] == "banana"
    assert data["api_key"] == "k1"
    assert data["nested"]["password"] == "p"


def test_emit_json_parses_and_masks(capsys):
    output.emit([{"name": "a", "api_key": "sekrit", "tokens": 7}], ["name"], "json")
    out = capsys.readouterr().out
    rows = json.loads(out)
    assert rows == [{"name": "a", "api_key": "***", "tokens": 7}]
    assert "sekrit" not in out


def test_scrub_and_refuse_hide_credentials(capsys):
    assert output.refuse("bad url https://u:p@host/v1?api_key=abc&x=1 and token=xyz") == 2
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert err.startswith("arena: ")
    assert "u:p@" not in err and "abc" not in err and "xyz" not in err
    assert "https://***@host/v1?api_key=***&x=1" in err
    assert "token=***" in err


def test_scrub_hides_apikey_and_passwd_values_too():
    s = output.scrub("apikey=a1 passwd=p2 monkey=banana tokens=12")
    assert "a1" not in s and "p2" not in s
    assert "monkey=banana tokens=12" in s


def test_scrub_hides_a_url_password_that_holds_an_at_sign():
    """171: userinfo runs to the last `@` before the path, so no tail of the password is left."""
    assert output.scrub("postgres://user:p@ss@host/db") == "postgres://***@host/db"
    assert output.scrub("https://u:p%40ss@h/x") == "https://***@h/x"
    assert output.scrub("see https://u:p@ss@h:8080/v1?x=1 now") == "see https://***@h:8080/v1?x=1 now"


def test_scrub_leaves_an_at_sign_after_the_host_alone():
    assert output.scrub("https://x.com/a@b") == "https://x.com/a@b"
    assert output.scrub("https://x.com?mail=a@b.c") == "https://x.com?mail=a@b.c"
    assert output.scrub("mailto:a@b.c") == "mailto:a@b.c"


@requires_repo_git
def test_launcher_is_executable_and_runs_from_another_cwd(tmp_path):
    launcher = REPO_ROOT / "arena"
    assert launcher.stat().st_mode & stat.S_IXUSR
    staged = subprocess.run(
        ["git", "ls-files", "-s", "arena"], cwd=REPO_ROOT, capture_output=True, text=True
    )
    assert staged.stdout.startswith("100755 "), staged.stdout
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [sys.executable, str(launcher), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "profile" in proc.stdout
    direct = subprocess.run([str(launcher), "--help"], cwd=tmp_path, env=env, capture_output=True)
    assert direct.returncode == 0
