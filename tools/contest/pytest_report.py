"""Best-effort pytest statistics exported after contest patches are ready."""
from __future__ import annotations

import logging
import re
import subprocess
import sys
from pathlib import Path


_EVENT = re.compile(
    r"staging preflight:|harvest pytest dispatched to |"
    r"local pytest preflight:|local harvest pytest completed:|pytest execution finished:"
)
_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pytest_host_report.py"
_LOG = logging.getLogger(__name__)


class PytestEvents(logging.Handler):
    """Keep only the runner events understood by the reporting script."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s"))

    def emit(self, record):
        try:
            if _EVENT.search(record.getMessage()):
                self.lines.append(self.format(record))
        except Exception:
            # Statistics must never interrupt a test or the contest.
            pass


def write_report(out_dir: Path, events: PytestEvents, legs=(), *, resume=False) -> None:
    """Run the existing script after export. Reporting failures are nonfatal."""
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        event_path = out_dir / "pytest-host-events.log"
        # A resumed round retains the events from its earlier invocation.
        with event_path.open("a" if resume else "w", encoding="utf-8") as stream:
            for line in events.lines:
                stream.write(line + "\n")
        command = [sys.executable, str(_SCRIPT), str(out_dir), "--runner-log", str(event_path)]
        for leg in legs:
            command.extend(("--decisions-dir", str(leg)))
        for suffix, options in (("txt", []), ("json", ["--json"])):
            result = subprocess.run(command + options, capture_output=True, text=True,
                                    timeout=60, check=True)
            (out_dir / f"pytest-host-report.{suffix}").write_text(result.stdout, encoding="utf-8")
        _LOG.info("Pytest host report: %s", out_dir / "pytest-host-report.txt")
        _LOG.info("Pytest host JSON: %s", out_dir / "pytest-host-report.json")
    except Exception as exc:  # noqa: BLE001 — reporting cannot invalidate exported patches
        _LOG.warning("Could not write pytest host report: %s", exc)
