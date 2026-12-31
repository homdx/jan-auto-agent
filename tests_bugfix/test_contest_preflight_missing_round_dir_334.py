"""WORKFLOW-6 regression guard for a not-yet-created output mount."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.contest.cli import _isolation_preflight_writable_paths  # noqa: E402


def test_observer_preflight_skips_round_output_before_it_exists(tmp_path):
    """The offline preflight must not ask bwrap to mount a missing output dir."""
    target = tmp_path / "target"
    target.mkdir()
    out_dir = target / "contest-out" / "334"

    assert _isolation_preflight_writable_paths(target, out_dir) == [target.resolve()]

    out_dir.mkdir(parents=True)
    assert _isolation_preflight_writable_paths(target, out_dir) == [
        target.resolve(), out_dir.resolve()]
