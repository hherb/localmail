# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The shutdown budget, and how each side of it is spent.

Two processes hold a stake in one number. The daemon
(`Daemon.run_forever`'s teardown) spends `daemon.shutdown_grace_seconds`
winding its worker threads down; `DaemonSupervisor.stop()` waits before
SIGKILLing the child. Before #221 both read *the same* config value, but the
daemon's teardown joined each thread with its own timeout — `2 × grace` per
account, non-overlapping — so with two or more accounts a perfectly healthy
child was SIGKILLed on every stop and restart.

The fix's parts live here so they cannot drift apart:

* `wind_down_threads` (with `remaining_seconds`) lets the daemon spend the
  budget as **one wall-clock deadline** across every join instead of a
  per-thread timeout, making `shutdown_grace_seconds` mean what its name says.
* `unfinished_names` says which workers outlived that deadline, and
  `thread_stack` what each of them was doing.
* `supervisor_kill_after` derives the supervisor's kill deadline from that
  budget, adding the margin the child needs *after* its last join (closing the
  pool, final log line, interpreter teardown).

`remaining_seconds` and `supervisor_kill_after` are pure. `wind_down_threads`
lives beside them rather than in `daemon.py` because it is the sole consumer of
the first and the counterpart to the second — split across two files, one is
edited without seeing the other, which is exactly how the budgets drifted apart
in the first place. It does no IO: it only calls `set()` and `join()` on the
objects it is handed, and reads an injected clock.

Top-level rather than under `serve/` because both a serve-side module
(`serve/app.py`) and the daemon itself import it — same placement reasoning as
`retry.py` and `ocr_policy.py`.
"""
from __future__ import annotations

import sys
import threading
import time
import traceback
from typing import Callable, Protocol, Sequence

# Slack between the child's own shutdown budget and the supervisor's SIGKILL.
# It covers the fixed work that follows the last thread join — `pool.close()`,
# the final log line, interpreter teardown — none of which is inside the
# grace budget. Deliberately a constant rather than a config knob: it is not a
# policy an operator would tune, it is the fixed cost of an orderly exit. Any
# value > 0 restores the contract ("the supervisor outwaits the child"); 5s is
# generous enough that a loaded host does not turn a clean stop into a SIGKILL.
SUPERVISOR_KILL_MARGIN_S = 5.0


def remaining_seconds(*, deadline: float, now: float) -> float:
    """Seconds left until `deadline`, never negative.

    Both arguments come from the same monotonic clock. The clamp matters:
    `threading.Thread.join(timeout=<negative>)` returns immediately instead of
    raising, so passing a negative remainder would silently skip the wait for
    every thread after the budget ran out while still *looking* like a join.
    Clamped, an exhausted budget means "check once, don't block" — which is
    what a caller past its deadline actually wants.
    """
    return max(0.0, deadline - now)


def supervisor_kill_after(child_grace_seconds: float) -> float:
    """How long the supervisor waits after SIGTERM before it SIGKILLs.

    Strictly greater than the child's own shutdown budget: the child is still
    doing bounded, healthy work (closing its connection pool, logging, exiting)
    when its last join returns, and killing it at that exact instant turns
    every ordinary stop into a SIGKILL.
    """
    return child_grace_seconds + SUPERVISOR_KILL_MARGIN_S


class Stoppable(Protocol):
    """A `threading.Event`-shaped stop signal."""

    def set(self) -> None: ...


class Joinable(Protocol):
    """A `threading.Thread`-shaped joinable worker."""

    def join(self, timeout: float | None = None) -> None: ...


def unfinished_names(threads: Sequence[threading.Thread]) -> list[str]:
    """Names of the threads still running, for the caller's warning.

    Asked after the joins, rather than inferred from an empty budget: a thread
    can finish on the last join.
    """
    return [t.name for t in threads if t.is_alive()]


def thread_stack(thread: threading.Thread) -> str:
    """Where `thread` is right now, or "" once it has finished.

    A name alone does not say whether a worker was mid-sync, waiting on a
    server or waiting on the database. Shows no source: that is read from disk
    now, and a deploy has replaced the files by the time it stops the daemon.
    """
    # Not redundant: a finished thread keeps its ident, which a new one can get.
    if not thread.is_alive():
        return ""
    frame = sys._current_frames().get(thread.ident or 0)
    if frame is None:
        return ""
    calls = [
        f'  File "{f.f_code.co_filename}", line {line}, in {f.f_code.co_name}\n'
        for f, line in traceback.walk_stack(frame)
    ]
    return "".join(reversed(calls))


def wind_down_threads(
    *,
    stop_events: Sequence[Stoppable],
    threads: Sequence[Joinable],
    grace_seconds: float,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Signal every worker, then join them all against ONE deadline (#221 A).

    Setting every stop event *before* the first join is the load-bearing part.
    The old teardown interleaved them — `Daemon._teardown_account` per account,
    each joining idle then poll with a full `shutdown_grace_seconds` timeout
    apiece — so account 2 did not even learn it should stop until account 1's
    joins had expired, and the real worst case was `2 × accounts × grace`.
    Meanwhile `DaemonSupervisor.stop()` waited exactly one `grace` before
    SIGKILL, so with two or more accounts an ordinary stop or restart killed a
    perfectly healthy child.

    Signalled up-front the workers wind down concurrently, so the budget bounds
    the *slowest* one instead of their sum and `shutdown_grace_seconds` means
    what its name says.

    `clock` is injected so the budget arithmetic is unit-testable without
    sleeping.
    """
    for event in stop_events:
        event.set()
    deadline = clock() + grace_seconds
    for thread in threads:
        thread.join(timeout=remaining_seconds(deadline=deadline, now=clock()))
