"""Regression guard for black-box assertions unsupported by probe fixtures."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.contest import interface_check as ic  # noqa: E402


_PACK = ic.BlackBoxPack.from_dict({
    "version": 1,
    "pack_id": "fixture-dataflow",
    "required": True,
    "ticket_sha": "1" * 40,
    "base_sha": "2" * 40,
    "target_profile_sha256": "3" * 64,
    "probes": [{
        "id": "inventory",
        "argv": ["python3", "probes/check.py"],
        "timeout_sec": 30,
        "needs_port": False,
        "checks": [{
            "id": "all_timeout_visible",
            "expectation": (
                "Both input DXF paths appear in the public source_inventory "
                "after discovery returns no points."
            ),
            "acceptance_ids": ["A1"],
        }],
    }],
})

_INCONSISTENT_PROBE = """\
input_paths = ["/tmp/first.dxf", "/tmp/second.dxf"]

def discover(_path):
    return {"points": []}

response = public_api(input_paths, discover=discover)
inventory_present = all(path in json.dumps(response) for path in input_paths)
"""


def test_author_and_reviewer_prompts_require_fixture_to_response_dataflow():
    """Checks must not expect public output absent from the probe's own setup."""
    draft = ic.build_draft_prompt(
        "Preserve source registration timeout evidence.", ["A1"],
        "The public response exposes inventory derived from discovered points.",
        "profile text",
    )
    review = ic.build_review_prompt(
        "Preserve source registration timeout evidence.", ["A1"], _PACK,
        probe_sources={"probes/check.py": _INCONSISTENT_PROBE},
    )

    for prompt in (draft, review):
        lowered = prompt.lower()
        assert "trace each asserted value from the probe inputs" in lowered
        assert "stub/fake return values" in lowered
        assert "public contract" in lowered
    assert _INCONSISTENT_PROBE in review
