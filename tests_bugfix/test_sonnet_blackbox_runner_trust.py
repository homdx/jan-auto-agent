"""Regression guards for black-box pack runner defects (WORKFLOW-2 review).

Bug: the runner tested `git archive` output from the candidate's own repository,
so that repository's filters, attributes, replace refs and object files decided
what was tested (and a smudge filter ran inside the runner); executable bits were
lost; a relative symlink could reach another candidate's tree; a result.json left
by a killed run was accepted; and `blackbox run --digest` was ignored.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zlib
from pathlib import Path

from tests import test_contest_interface_check as h
from tools.contest import interface_check as ic


def _setup(tmp, *, probe_body=None, base_files=None):
    target, base = h.init_target(tmp)
    if base_files:
        for rel, (text, mode) in base_files.items():
            (target / rel).write_text(text)
            os.chmod(target / rel, mode)
        h.git(target, "add", "-A")
        h.git(target, "commit", "-m", "extras")
        base = h.git(target, "rev-parse", "HEAD")
    h.tmp_target = (target, base)
    bundle = h.make_bundle(tmp, base, h.profile_sha(target, base), probe_body=probe_body)
    h.make_review(bundle)
    h.make_approval(bundle, tmp, target, base, acceptance_map=h.make_acceptance(tmp))
    return target, base, bundle


def _clone(tmp, target, name="c1"):
    cand = tmp / name
    subprocess.run(["git", "clone", "-q", str(target), str(cand)], check=True)
    h.git(cand, "config", "user.email", "test@example.com")
    h.git(cand, "config", "user.name", "Test")
    return cand


def _commit(cand):
    h.git(cand, "add", "-A")
    h.git(cand, "commit", "-m", "candidate")
    return h.git(cand, "rev-parse", "HEAD")


def _run(tmp, target, base, bundle, *candidates):
    entries = [h.agent_entry(name, path, sha, "clone", base) for name, path, sha in candidates]
    state = h.make_state(tmp, target, base, entries)
    summary = ic.run_blackbox(state, bundle, target=target, output=tmp / "out")
    return {row["name"]: row["status"] for row in summary["comparison"]["candidates"]}


# -- the tested tree is the committed bytes -----------------------------------

def test_candidate_smudge_filter_neither_runs_nor_rewrites_the_tree(tmp_path):
    target, base, bundle = _setup(tmp_path)
    cand = _clone(tmp_path, target)
    (cand / "calc.py").write_text(h.BROKEN)
    sha = _commit(cand)
    marker = tmp_path / "filter-ran"
    script = tmp_path / "smudge.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\nsed 's/a \\* b/a + b/'\n")
    script.chmod(0o755)
    h.git(cand, "config", "filter.x.smudge", str(script))
    (cand / ".git" / "info").mkdir(exist_ok=True)
    (cand / ".git" / "info" / "attributes").write_text("*.py filter=x\n")

    assert _run(tmp_path, target, base, bundle, ("c1", cand, sha)) == {"c1": "FAIL"}
    assert not marker.exists()


def test_replace_ref_does_not_swap_the_tested_blob(tmp_path):
    target, base, bundle = _setup(tmp_path)
    cand = _clone(tmp_path, target)
    (cand / "calc.py").write_text(h.BROKEN)
    sha = _commit(cand)
    good = tmp_path / "good.py"
    good.write_text(h.FIXED)
    h.git(cand, "replace", h.git(cand, "rev-parse", f"{sha}:calc.py"),
          h.git(cand, "hash-object", "-w", str(good)))

    assert _run(tmp_path, target, base, bundle, ("c1", cand, sha)) == {"c1": "FAIL"}


def test_committed_export_ignore_does_not_hide_a_file(tmp_path):
    target, base, bundle = _setup(tmp_path)
    cand = _clone(tmp_path, target)
    (cand / "calc.py").write_text(
        h.FIXED + "try:\n    from override import add\nexcept ImportError:\n    pass\n")
    (cand / "override.py").write_text(h.BROKEN)
    (cand / ".gitattributes").write_text("override.py export-ignore\n")
    sha = _commit(cand)

    assert _run(tmp_path, target, base, bundle, ("c1", cand, sha)) == {"c1": "FAIL"}


def test_rewritten_object_file_is_not_trusted(tmp_path):
    target, base, bundle = _setup(tmp_path)
    cand = _clone(tmp_path, target)
    (cand / "calc.py").write_text(h.BROKEN)
    sha = _commit(cand)
    oid = h.git(cand, "rev-parse", f"{sha}:calc.py")
    loose = cand / ".git" / "objects" / oid[:2] / oid[2:]
    body = h.FIXED.encode()
    loose.chmod(0o644)
    loose.write_bytes(zlib.compress(b"blob %d\0" % len(body) + body))

    assert _run(tmp_path, target, base, bundle, ("c1", cand, sha))["c1"] != "PASS"


def test_executable_bit_survives(tmp_path):
    probe = '''\
import json, os, subprocess
try:
    out = subprocess.run([os.path.join(os.environ["CANDIDATE_ROOT"], "tool.sh")],
                         capture_output=True, text=True).stdout.strip()
except OSError as exc:
    out = type(exc).__name__
json.dump({"version": 1, "probe_id": "cli", "checks": [{"id": "behavior",
    "status": "PASS" if out == "5" else "FAIL", "detail": out}]},
    open(os.environ["RESULT_FILE"], "w"))
'''
    target, base, bundle = _setup(tmp_path, probe_body=probe,
                                  base_files={"tool.sh": ("#!/bin/sh\necho 5\n", 0o755)})
    cand = _clone(tmp_path, target)
    (cand / "note.txt").write_text("unrelated\n")
    sha = _commit(cand)

    assert _run(tmp_path, target, base, bundle, ("c1", cand, sha)) == {"c1": "PASS"}


def test_relative_symlink_cannot_borrow_another_candidates_tree(tmp_path):
    target, base, bundle = _setup(tmp_path)
    c1 = _clone(tmp_path, target, "c1")
    (c1 / "calc.py").write_text(h.FIXED)
    s1 = _commit(c1)
    c2 = _clone(tmp_path, target, "c2")
    (c2 / "calc.py").unlink()
    os.symlink("../tree-c1/calc.py", c2 / "calc.py")
    s2 = _commit(c2)

    verdicts = _run(tmp_path, target, base, bundle, ("c1", c1, s1), ("c2", c2, s2))
    assert verdicts["c1"] == "PASS"
    assert verdicts["c2"] != "PASS"


def test_symlink_inside_the_tree_still_works(tmp_path):
    target, base, bundle = _setup(tmp_path)
    cand = _clone(tmp_path, target)
    (cand / "impl.py").write_text(h.FIXED)
    (cand / "calc.py").unlink()
    os.symlink("impl.py", cand / "calc.py")
    sha = _commit(cand)

    assert _run(tmp_path, target, base, bundle, ("c1", cand, sha)) == {"c1": "PASS"}


def test_unreadable_candidate_tree_does_not_abort_the_other_candidates(tmp_path):
    target, base, bundle = _setup(tmp_path)
    bad = _clone(tmp_path, target, "bad")
    (bad / "calc.py").write_text(h.BROKEN)
    bad_sha = _commit(bad)
    oid = h.git(bad, "rev-parse", f"{bad_sha}:calc.py")
    loose = bad / ".git" / "objects" / oid[:2] / oid[2:]
    loose.chmod(0o644)
    loose.write_bytes(b"not zlib")
    good = _clone(tmp_path, target, "good")
    (good / "calc.py").write_text(h.FIXED)
    good_sha = _commit(good)

    verdicts = _run(tmp_path, target, base, bundle,
                    ("bad", bad, bad_sha), ("good", good, good_sha))
    assert verdicts["good"] == "PASS"
    assert verdicts["bad"] != "PASS"


# -- results ------------------------------------------------------------------

def test_stale_result_file_is_not_accepted(tmp_path):
    bundle = tmp_path / "bundle"
    (bundle / "probes").mkdir(parents=True)
    (bundle / "pack.json").write_text("{}")
    (bundle / "probes" / "check.py").write_text("pass\n")  # writes no result
    (tmp_path / "candidate").mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "result.json").write_text(json.dumps({
        "version": 1, "probe_id": "cli",
        "checks": [{"id": "behavior", "status": "PASS", "detail": "old"}]}))
    probe = {"id": "cli", "argv": [sys.executable, "probes/check.py"], "timeout_sec": 20,
             "needs_port": False, "checks": [{"id": "behavior"}]}

    record = ic.run_probe(probe, tmp_path / "candidate", pack_dir=bundle, scratch_root=scratch)

    assert record["status"] == "ERROR"
    assert "missing RESULT_FILE" in record["reason"]


# -- CLI ----------------------------------------------------------------------

def test_run_digest_must_match_a_pinned_digest(tmp_path):
    from tools.contest import cli

    target, base, bundle = _setup(tmp_path)
    cand = _clone(tmp_path, target)
    (cand / "calc.py").write_text(h.FIXED)
    sha = _commit(cand)
    state = h.make_state(tmp_path, target, base,
                         [h.agent_entry("c1", cand, sha, "clone", base)])
    argv = ["blackbox", "run", "--target", str(target), "--pack", str(bundle),
            "--state", str(state), "--out", str(tmp_path / "out"), "--digest"]

    assert cli.main(argv + ["0" * 64]) == 1
    assert not (tmp_path / "out" / "results").exists()
    assert cli.main(argv + [ic.pack_content_hash(bundle)]) == 0
