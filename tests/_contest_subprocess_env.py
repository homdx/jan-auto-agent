"""Environment helpers for subprocess tests that run inside Kilo sessions."""

from __future__ import annotations

import os


_CONTEST_WORKER_ENV = (
    "PYTEST_PLUGINS",
    "PYTEST_XDIST_AUTO_NUM_WORKERS",
    "CONTEST_PYTEST_WORKERS_FILE",
)


def clean_external_pytest_env(env=None):
    """Return an environment without the contest-only pytest worker plugin.

    Kilo contestant sessions set these variables so the entrant's own pytest
    command shares the round worker pool. A test that launches pytest against
    an unrelated temporary or archived project must not carry that plugin
    request into the child: its PYTHONPATH points at the child project, where
    ``contest_pytest_workers`` is intentionally absent.
    """
    result = dict(os.environ if env is None else env)
    for key in _CONTEST_WORKER_ENV:
        result.pop(key, None)
    return result
