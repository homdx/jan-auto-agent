"""Regression guards for defects found reviewing feature-a (black-box check and plan input)."""

import json
import os
import subprocess

import pytest

from tools.contest import interface_check as ic


def _git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", *args],
        text=True).strip()


def _repo(tmp_path, files, links=None, executable=()):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if name in executable:
            path.chmod(0o755)
    for name, target in (links or {}).items():
        os.symlink(target, repo / name)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "x")
    return repo


def test_materialize_keeps_the_executable_bit(tmp_path):
    repo = _repo(tmp_path, {"bin/tool": "#!/bin/sh\necho hi\n", "a.py": "x\n"},
                 executable={"bin/tool"})
    sibling = tmp_path / "tree.tar"
    sibling.write_bytes(b"untouched")
    out = ic.materialize_commit(repo, "HEAD", tmp_path / "tree")
    assert sibling.read_bytes() == b"untouched"
    assert os.access(out / "bin" / "tool", os.X_OK)
    assert not os.access(out / "a.py", os.X_OK)


def test_materialize_ignores_export_attributes(tmp_path):
    repo = _repo(tmp_path, {".gitattributes": "a.py export-ignore\nb.py export-subst\n",
                            "a.py": "x = 1\n", "b.py": "v = '$Format:%H$'\n"})
    out = ic.materialize_commit(repo, "HEAD", tmp_path / "tree")
    assert (out / "a.py").read_text() == "x = 1\n"
    assert (out / "b.py").read_text() == "v = '$Format:%H$'\n"


def _pack():
    check = ic.Check("c", "e", ("A",))
    probes = tuple(ic.Probe(p, ("x",), 1, False, (check,)) for p in ("p1", "p2"))
    return ic.BlackBoxPack(1, "k", True, "0" * 40, "0" * 40, "0" * 64, probes)


@pytest.mark.parametrize("failing,errored", [("p1", "p2"), ("p2", "p1")])
def test_an_observed_regression_survives_an_errored_probe(failing, errored):
    def cell(status):
        return {"status": status, "checks": [{"id": "c", "status": status, "detail": ""}]}

    base = {"base::p1": cell("PASS"), "base::p2": cell("PASS")}
    candidate = {"w": {"probes": {
        failing: cell("FAIL"), errored: {"status": "ERROR", "checks": []}}}}
    eligible = [{"name": "w", "commit": "1" * 40}]
    comparison = ic.build_comparison(1, 1, "t", "0" * 40, _pack(), "h",
                                     base, candidate, eligible)
    assert comparison["candidates"][0]["status"] == "FAIL"
    report = ic.build_blackbox_report({"candidates": eligible, "pack": {}}, _pack(),
                                      None, comparison, {}, status="RUN")
    assert report["status"] == "FAIL"


def test_lone_surrogate_in_a_probe_result_is_rejected():
    payload = (b'{"version":1,"probe_id":"p","checks":'
               b'[{"id":"c","status":"FAIL","detail":"\\udcff"}]}')
    with pytest.raises(ic.ResultError):
        ic.validate_result(payload, "p")


def test_url_argv_does_not_break_a_drafted_bundle(tmp_path):
    reply = json.dumps({"pack_id": "k", "probes": [{
        "id": "p", "argv": ["python3", "probes/c.py", "--url", "http://127.0.0.1/health"],
        "timeout_sec": 5, "needs_port": False,
        "checks": [{"id": "c", "expectation": "e", "acceptance_ids": ["A"]}]}],
        "sources": {"probes/c.py": "print(1)\n"}})
    out = tmp_path / "bundle"
    ic.draft_pack("ticket", ["A"], llm_call=lambda _prompt: reply, out=out)
    assert ic.load_pack(out).pack_id == "k"
