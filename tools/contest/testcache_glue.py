"""Ticket 212 — the cache gate one agent's permission handler calls.

``TestCacheGate.ask`` is asked about every ``bash`` permission the policy was
about to let through. When the command is pytest runs and nothing else with an
effect, and the round's cache already holds each of those runs on this
worktree's present fingerprint, it answers with the one-line cached result (the
caller turns that into a ``reject`` the model reads as the tool's error);
otherwise it answers ``None`` and the command runs exactly as without a cache.
``TestCacheGate.harvest`` reads the finished ``bash`` parts of the session and
records the single-run ones that ended with a pytest summary line.

Nothing here raises into a run: every failure is "no answer".
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import time
from typing import Callable, Optional

from tools.contest import testcache
from tools.contest.testcache_store import TestRunCache, tree_fingerprint

_log = logging.getLogger(__name__)

#: Harmless first words: no effect on the tree; a pytest call wrapped in them is still pytest.
_HARMLESS = frozenset({
    "cd", "echo", "printf", "time", "date", "tail", "head", "true", "false",
    "exit", "set", "export", "unset", "wc", "grep", "cat", "ls", ":",
})
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_REDIRECT = re.compile(r"^\d*>+&?\d*(/dev/null)?$")
_SPLIT = re.compile(r"&&|\|\||;|\||\n")
#: Words that make a command worth asking the model about when it reads no pytest.
_MAYBE_TESTS = re.compile(r"test|check|suite|ci\b|verify", re.I)


def run_key(run: "testcache.PytestRun") -> str:
    """The opaque cache key of a parsed run: roots and flags, order-free, the
    working directory a ``cd`` put it in (HARDEN-28 C) and the environment
    assignments that reach pytest (HARDEN-29 F). A run in the worktree itself
    keeps the two-part key it always had."""
    key = [sorted(run.roots), sorted(run.flags)]
    env = sorted(getattr(run, "env", frozenset()) or ())
    if getattr(run, "cwd", "") or env:
        key.append(getattr(run, "cwd", "") or "")   # a positional slot: the env is always the 4th
    if env:
        key.append(env)
    return json.dumps(key)


def only_pytest_and_harmless(command: str) -> bool:
    """True when every part of *command* is a pytest call or a harmless helper.

    A part is judged by its first word (after leading ``VAR=…`` assignments and
    group punctuation); a command with any other word — ``rm``, ``git``,
    ``make``, ``python3 other.py`` — is not answered from the cache, because the
    cache would hide that part's effect.
    """
    flat = command.replace("⏎", "\n")
    for part in _SPLIT.split(flat):
        words = [w for w in part.replace("(", " ").replace(")", " ")
                 .replace("{", " ").replace("}", " ").split()
                 if w and not _REDIRECT.match(w)]
        while words and _ASSIGN.match(words[0]):
            words.pop(0)
        if not words:
            continue
        head = words[0].rsplit("/", 1)[-1]
        if head in _HARMLESS:
            continue
        if head in ("pytest", "py.test") or "pytest" in words[:4]:
            continue
        if head in ("python", "python3") and "pytest" in words[:4]:
            continue
        if head in ("nice", "ionice", "timeout", "env", "stdbuf") or words[0] == "/usr/bin/time":
            continue
        return False
    return True


class TestCacheGate:
    """One agent's view of the round's test-run cache."""

    __test__ = False  # not a pytest class

    def __init__(self, path, *, agent: str, share: str = "round",
                 classify: Optional[Callable] = None,
                 now: Callable[[], float] = time.time):
        self.cache = TestRunCache(path)
        self.agent = agent
        self.share = share if share in ("round", "agent") else "round"
        self._classify = classify
        self._now = now
        self._pending: dict = {}   # callID -> (runs, fingerprint)
        self._done: set = set()

    # ── what the command is ───────────────────────────────────────────────

    def _runs_of(self, command: str) -> list:
        if not isinstance(command, str) or not command.strip():
            return []
        bash_scripts = [command]
        runs = testcache.parse_pytest(command, bash_scripts=bash_scripts)
        if runs:
            if not only_pytest_and_harmless(command):
                return []
        elif self._classify is None or not _MAYBE_TESTS.search(command) or _SPLIT.search(command.strip()):
            # Only a single plain command may go to the gate model.
            return []
        # The shell must accept the command before we use a hit, remember a
        # miss for harvest, or consult the classifier. Bash treats a -c
        # operand as a string in the outer command, so check it separately.
        if not all(testcache.is_well_formed(script, extglob=False) for script in bash_scripts):
            return []
        if runs:
            return runs
        known, parsed = self.cache.classification(command)
        if known:
            return [_run_from_key(parsed)] if parsed else []
        run = None
        try:
            run = self._classify(command)
        except Exception:  # noqa: BLE001 — a failing model is "run directly"
            return []
        if run is None:
            return []   # not remembered: an overloaded model is not "not tests"
        self.cache.record_classification(command, run_key(run))
        return [run]

    # ── the ask ───────────────────────────────────────────────────────────

    def ask(self, props: dict, worktree) -> Optional[str]:
        """The cached one-line answer for this ask, or None to run as usual."""
        try:
            command = ((props.get("metadata") or {}).get("command")) or ""
            runs = self._runs_of(command)
            if not runs:
                return None
            fp = tree_fingerprint(worktree)
            if fp is None:
                return None
            lines = []
            for run in runs:
                entry = self.cache.lookup(run_key(run), fp)
                if entry is None or (self.share == "agent" and entry.get("agent") != self.agent):
                    callid = (props.get("tool") or {}).get("callID")
                    if callid:
                        self._pending[callid] = (runs, fp)
                    return None
                summary = testcache.Summary(**{
                    k: v for k, v in (entry.get("summary") or {}).items()
                    if k in {f.name for f in dataclasses.fields(testcache.Summary)}})
                lines.append(testcache.progress_line(
                    summary, age_s=max(0.0, self._now() - float(entry.get("t") or 0)),
                    agent=str(entry.get("agent") or "?"), wall_s=entry.get("wall_s")))
            return "cached: " + " | ".join(lines)
        except Exception as exc:  # noqa: BLE001 — never into a run
            _log.warning("test cache ask failed: %s: %s", type(exc).__name__, exc)
            return None

    # ── the record ────────────────────────────────────────────────────────

    def record_result(self, props: dict, output: str, *, wall_s: float = 0.0) -> bool:
        """Record a pytest result executed outside the normal Bash tool.

        Contest's optional SSH executor intercepts an approved pytest
        permission and returns its output as the permission response. Such a
        run never appears in ``harvest(parts)``, so record it here using the
        same pending call id, fingerprint and summary parser as normal tool
        output. A missing/failed summary remains uncached, just like harvest.
        """
        try:
            callid = (props.get("tool") or {}).get("callID")
            pending = self._pending.pop(callid, None) if callid else None
            if not pending or callid in self._done:
                return False
            self._done.add(callid)
            runs, fp = pending
            if len(runs) != 1:
                return False
            summary = testcache.summarise(str(output or ""), None)
            if summary is None:
                return False
            self.cache.record(run_key(runs[0]), fp, dataclasses.asdict(summary),
                              None, max(0.0, float(wall_s)), self.agent)
            return True
        except Exception as exc:  # noqa: BLE001 — cache failures never affect a test run
            _log.warning("test cache remote result record failed: %s: %s",
                         type(exc).__name__, exc)
            return False

    def harvest(self, parts) -> int:
        """Record the finished single-run pytest calls among *parts*; the count."""
        n = 0
        try:
            for part in parts or ():
                if not isinstance(part, dict) or part.get("tool") != "bash":
                    continue
                callid = part.get("callID")
                if callid not in self._pending or callid in self._done:
                    continue
                state = part.get("state") or {}
                if state.get("status") != "completed":
                    continue
                runs, fp = self._pending.pop(callid)
                self._done.add(callid)
                if len(runs) != 1:
                    continue
                summary = testcache.summarise(str(state.get("output") or ""), None)
                if summary is None:
                    continue
                t = state.get("time") or {}
                wall = (t["end"] - t["start"]) / 1000.0 if t.get("start") and t.get("end") else 0.0
                self.cache.record(run_key(runs[0]), fp, dataclasses.asdict(summary),
                                  None, wall, self.agent)
                n += 1
        except Exception as exc:  # noqa: BLE001
            _log.warning("test cache harvest failed: %s: %s", type(exc).__name__, exc)
        return n


def _run_from_key(key: Optional[str]) -> "testcache.PytestRun":
    roots, flags, *rest = json.loads(key) if key else ([], [])
    return testcache.PytestRun(roots=frozenset(roots), flags=frozenset(flags),
                               cwd=(rest[0] if rest else "") or "",
                               env=frozenset(rest[1]) if len(rest) > 1 else frozenset())
