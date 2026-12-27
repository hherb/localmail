# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""`shutdown_budget.wind_down_threads` — one wall-clock budget for the whole
teardown (#221 A).

The bug: `run_forever`'s teardown joined every thread with its *own*
`shutdown_grace_seconds` timeout — idle then poll per account, sequentially —
so the real worst case was `2 × accounts × grace` while `DaemonSupervisor.stop()`
waited exactly one `grace` before SIGKILL. With two or more accounts a healthy
child was killed on every stop and restart.

These tests drive a fake clock and fake threads, so they assert the *budget
arithmetic* deterministically — no sleeping, no real threads, no flakiness.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from datetime import datetime, timezone

import pytest

from localmail.config import Config
from localmail.daemon import AccountThreads, Daemon
from localmail.shutdown_budget import thread_stack, unfinished_names, wind_down_threads


class _FakeClock:
    """Monotonic clock the test advances by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _NeverFinishingThread:
    """A thread that always burns its whole join timeout — the worst case, and
    the one that used to multiply the budget."""

    def __init__(self, name: str, clock: _FakeClock, log: list) -> None:
        self.name = name
        self._clock = clock
        self._log = log
        self.timeouts: list[float] = []

    def join(self, timeout: float | None = None) -> None:
        assert timeout is not None
        self._log.append(("join", self.name, timeout))
        self.timeouts.append(timeout)
        self._clock.advance(timeout)

    def is_alive(self) -> bool:
        return True


class _RecordingEvent:
    def __init__(self, name: str, log: list) -> None:
        self.name = name
        self._log = log
        self.is_set_flag = False

    def set(self) -> None:
        self.is_set_flag = True
        self._log.append(("set", self.name))


def test_every_stop_event_is_set_before_the_first_join() -> None:
    """The load-bearing ordering claim.

    Signalling all workers *first* is what turns the budget into a total: the
    threads then wind down concurrently, so the deadline bounds the slowest one
    rather than the sum. Interleaving set/join (the old `_teardown_account`
    loop) means account 2 does not even learn it should stop until account 1's
    joins have expired.
    """
    log: list = []
    clock = _FakeClock()
    events = [_RecordingEvent(f"ev{i}", log) for i in range(3)]
    threads = [_NeverFinishingThread(f"t{i}", clock, log) for i in range(3)]

    wind_down_threads(
        stop_events=events, threads=threads, grace_seconds=30.0, clock=clock
    )

    kinds = [entry[0] for entry in log]
    assert kinds.count("set") == 3
    first_join = kinds.index("join")
    assert set(kinds[:first_join]) == {"set"}, (
        f"a join happened before every stop event was set: {log}"
    )


def test_total_join_time_never_exceeds_the_budget() -> None:
    """Six never-finishing threads (three accounts × idle+poll) must still cost
    at most one `grace`, not `2 × 3 × grace`."""
    clock = _FakeClock()
    threads = [_NeverFinishingThread(f"t{i}", clock, []) for i in range(6)]
    started = clock.now

    wind_down_threads(
        stop_events=[], threads=threads, grace_seconds=30.0, clock=clock
    )

    assert clock.now - started == 30.0
    assert sum(sum(t.timeouts) for t in threads) == 30.0


def test_threads_after_the_budget_is_spent_are_joined_with_zero_not_negative() -> None:
    """Past the deadline the remaining joins must still be *called* (so a
    thread that already finished is reaped) but must not block, and must never
    receive a negative timeout — `join(-1)` silently returns without waiting."""
    clock = _FakeClock()
    threads = [_NeverFinishingThread(f"t{i}", clock, []) for i in range(4)]

    wind_down_threads(
        stop_events=[], threads=threads, grace_seconds=10.0, clock=clock
    )

    assert threads[0].timeouts == [10.0]
    for t in threads[1:]:
        assert t.timeouts == [0.0]
    assert all(to >= 0.0 for t in threads for to in t.timeouts)


def test_works_with_real_events_and_threads() -> None:
    """Integration sanity: the real `threading` types satisfy the same shape."""
    stop = threading.Event()
    ran = threading.Event()

    def _body() -> None:
        stop.wait(timeout=5.0)
        ran.set()

    t = threading.Thread(target=_body, daemon=True)
    t.start()

    wind_down_threads(stop_events=[stop], threads=[t], grace_seconds=5.0)

    assert ran.is_set()
    assert not t.is_alive()


def test_unfinished_names_lists_only_the_threads_still_running() -> None:
    release = threading.Event()
    stuck = threading.Thread(target=release.wait, name="idle-stuck", daemon=True)
    done = threading.Thread(target=lambda: None, name="poll-done", daemon=True)
    stuck.start()
    done.start()
    done.join()
    try:
        assert unfinished_names([stuck, done]) == ["idle-stuck"]
    finally:
        release.set()
        stuck.join()


def test_thread_stack_shows_where_a_running_thread_is() -> None:
    release = threading.Event()

    def parked_here() -> None:
        release.wait()

    thread = threading.Thread(target=parked_here, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while "in wait" not in thread_stack(thread) and time.monotonic() < deadline:
        time.sleep(0.001)  # started is not yet parked
    try:
        stack = thread_stack(thread)
        assert "in parked_here" in stack
        assert stack.index("parked_here") < stack.index("in wait")  # oldest first
        # No quoted source: it is read from disk, and a deploy has replaced the
        # files by the time it stops the daemon.
        assert "release.wait()" not in stack
    finally:
        release.set()
        thread.join()


def test_thread_stack_of_a_thread_that_is_gone_is_empty() -> None:
    """It may finish between the warning and the look at its stack."""
    thread = threading.Thread(target=lambda: None)
    assert thread_stack(thread) == ""  # not started: no ident yet
    thread.start()
    thread.join()
    assert thread_stack(thread) == ""
    # The system hands idents out again; the stack would be another thread's.
    thread._ident = threading.get_ident()  # type: ignore[attr-defined]
    assert thread_stack(thread) == ""


DAEMON_LOGGER = "localmail.daemon"
SHORT_GRACE_S = 0.05
AMPLE_GRACE_S = 10.0


def _daemon(db_dsn, *, grace_s: float) -> Daemon:
    return Daemon(Config.model_validate({
        "database": {"dsn": db_dsn}, "daemon": {"shutdown_grace_seconds": grace_s},
    }))


def _warnings(caplog) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if r.name == DAEMON_LOGGER and r.levelname == "WARNING"
    ]


@pytest.fixture
def stuck() -> Iterator[threading.Thread]:
    """A running thread that ignores every stop event."""
    release = threading.Event()
    thread = threading.Thread(target=release.wait, name="idle-stuck", daemon=True)
    thread.start()
    yield thread
    release.set()
    thread.join()


def _worker(stop: threading.Event, name: str) -> threading.Thread:
    thread = threading.Thread(target=stop.wait, name=name, daemon=True)
    thread.start()
    return thread


def _add_account(daemon: Daemon, idle_thread: threading.Thread | None = None) -> None:
    stop = threading.Event()
    idle_thread = idle_thread or _worker(stop, "idle-ok")
    daemon._account_threads[1] = AccountThreads(
        account_id=1, updated_at=datetime.now(timezone.utc), stop_event=stop,
        idle_thread=idle_thread, poll_thread=_worker(stop, "poll-ok"),
    )


def test_the_shutdown_warning_names_only_the_thread_that_overran(
    db_dsn, db_conn, caplog, stuck,
) -> None:
    """"Some worker threads" left two overruns on the DGX unexplained."""
    daemon = _daemon(db_dsn, grace_s=SHORT_GRACE_S)
    daemon._worker_threads.append(stuck)
    daemon._shutdown_all_threads(None)
    warning, stack = _warnings(caplog)
    assert warning.endswith("still running: idle-stuck")
    assert "idle-stuck" in stack and "in wait" in stack


def test_threads_that_finish_when_told_to_stop_are_not_reported(
    db_dsn, db_conn, caplog,
) -> None:
    """They are all running when the shutdown begins; it asks after the joins."""
    daemon = _daemon(db_dsn, grace_s=AMPLE_GRACE_S)
    _add_account(daemon)
    daemon._shutdown_all_threads(None)
    assert _warnings(caplog) == []


def test_a_shutdown_with_no_budget_left_and_nothing_running_does_not_warn(
    db_dsn, db_conn, caplog,
) -> None:
    daemon = _daemon(db_dsn, grace_s=0.0)
    daemon._shutdown_all_threads(None)
    assert _warnings(caplog) == []


def test_a_torn_down_account_whose_thread_is_stuck_is_reported(
    db_dsn, db_conn, caplog, stuck,
) -> None:
    """It logged "stopped workers", and a later shutdown knew nothing of it."""
    caplog.set_level("INFO", logger=DAEMON_LOGGER)
    daemon = _daemon(db_dsn, grace_s=SHORT_GRACE_S)
    _add_account(daemon, stuck)

    daemon._teardown_account(1)

    warning, stack = _warnings(caplog)
    assert "idle-stuck" in warning and "poll-ok" not in warning
    assert "idle-stuck" in stack and "in wait" in stack
    assert not any("stopped workers" in r.getMessage() for r in caplog.records)

    caplog.clear()
    daemon._shutdown_all_threads(None)
    warning, _stack = _warnings(caplog)
    assert warning.endswith("still running: idle-stuck")


def test_a_clean_teardown_says_stopped_and_does_not_warn(
    db_dsn, db_conn, caplog,
) -> None:
    caplog.set_level("INFO", logger=DAEMON_LOGGER)
    daemon = _daemon(db_dsn, grace_s=AMPLE_GRACE_S)
    _add_account(daemon)

    daemon._teardown_account(1)

    assert _warnings(caplog) == []
    assert any("stopped workers" in r.getMessage() for r in caplog.records)
