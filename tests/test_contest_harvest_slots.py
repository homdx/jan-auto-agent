"""Offline concurrency tests for configurable contest harvest slots."""

import threading
import time
from types import SimpleNamespace

import pytest

from tools.contest import runner


def wait_for_status(lock, name, state, timeout=10):
    """Wait for a specific observable queue state."""
    deadline = time.monotonic() + timeout
    tick = threading.Event()
    while time.monotonic() < deadline:
        status = lock.status(name)
        if status and status[0] == state:
            return status
        tick.wait(0.01)
    pytest.fail(f"{name} never entered {state}: {lock.status(name)}")


@pytest.mark.parametrize("limit", [1, 2, 4])
def test_harvests_use_configured_slots_and_release_on_failure(monkeypatch, tmp_path, limit):
    lock = runner._TestRunsLock()
    lock.configure(limit)
    suites = runner._SuiteSlots()
    suites.configure(limit + 1)
    monkeypatch.setattr(runner, "_TEST_RUNS_LOCK", lock)
    monkeypatch.setattr(runner, "_SUITE_SLOTS", suites)
    release = [threading.Event() for _ in range(limit + 1)]
    entered = [threading.Event() for _ in release]
    errors = []

    def harvest(index):
        try:
            with runner._RootsHold(f"agent-{index}", tmp_path / str(index), 0, limit + 1):
                entered[index].set()
                if not release[index].wait(15):
                    errors.append("release timed out")
                if index == 0:
                    raise ValueError("simulated failed harvest")
        except ValueError:
            pass
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=harvest, args=(i,), daemon=True)
               for i in range(limit + 1)]
    try:
        for i in range(limit):
            threads[i].start()
            assert entered[i].wait(10)
        threads[limit].start()
        assert wait_for_status(lock, f"agent-{limit}", "queued")[2] == limit
        assert not entered[limit].is_set()
        release[0].set()
        assert entered[limit].wait(10), "failed harvest did not release its slot"
    finally:
        for event in release:
            event.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(10)
    assert not errors
    assert not any(thread.is_alive() for thread in threads)
    assert not lock._entries
    assert not suites._entries


def test_cannot_reconfigure_active_harvest():
    lock = runner._TestRunsLock()
    lock.enter("active")
    try:
        with pytest.raises(RuntimeError, match="active"):
            lock.configure(2)
    finally:
        lock.exit("active")
    lock.configure(2)


def test_harvest_waiting_for_shared_suite_slot_is_reported_as_queued(monkeypatch, tmp_path):
    lock = runner._TestRunsLock()
    lock.configure(2)
    suites = runner._SuiteSlots()
    suites.configure(1)
    monkeypatch.setattr(runner, "_TEST_RUNS_LOCK", lock)
    monkeypatch.setattr(runner, "_SUITE_SLOTS", suites)
    entered, release = threading.Event(), threading.Event()

    def first():
        with runner._RootsHold("first", tmp_path / "first", 0, 1):
            entered.set()
            release.wait(15)

    def second():
        with runner._RootsHold("second", tmp_path / "second", 0, 1):
            pass

    a = threading.Thread(target=first, daemon=True)
    b = threading.Thread(target=second, daemon=True)
    a.start()
    try:
        assert entered.wait(10)
        b.start()
        wait_for_status(suites, "second:harvest", "queued")
        status = runner._lock_status(SimpleNamespace(agent=SimpleNamespace(name="second")))
        assert status[0] == "queued"
    finally:
        release.set()
        a.join(10)
        if b.ident is not None:
            b.join(10)
        suites.reset()
    assert not a.is_alive() and not b.is_alive()
