# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Both per-account worker loops wait minutes, not seconds, once the server
answers that the account is over its quota."""

from __future__ import annotations

import imaplib
import logging
from collections.abc import Callable, Iterator
from types import SimpleNamespace

import pytest

from localmail import idle as idle_mod
from localmail import poller as poller_mod
from localmail import reconnect
from localmail.idle import MAX_BACKOFF_SECONDS, run_inbox_idle_loop
from localmail.poller import run_poll_loop
from localmail.reconnect import QUOTA_BACKOFF_INITIAL_S, QUOTA_BACKOFF_MAX_S

OVER_QUOTA = imaplib.IMAP4.abort(
    "command: LIST => [OVERQUOTA] Account exceeded command or bandwidth limits."
)
DROPPED = OSError("dropped")
HEARTBEAT_S = 30.0
POLL_SECONDS = 300


class _RecordingStop:
    """A stop event that records every piece it was asked to wait and is set
    once `rounds` failures have been waited out in full."""

    def __init__(self, rounds: int) -> None:
        self.slices: list[float] = []
        self._rounds = rounds
        self.failures_waited = 0

    def is_set(self) -> bool:
        return self.failures_waited >= self._rounds

    def wait(self, timeout: float) -> bool:
        self.slices.append(timeout)
        return self.is_set()


@pytest.fixture
def beats(monkeypatch) -> list[dict]:
    recorded: list[dict] = []

    def beat(pool, **fields) -> None:
        recorded.append(fields)

    for module in (reconnect, idle_mod, poller_mod):
        monkeypatch.setattr(module, "safe_heartbeat", beat)
    return recorded


def _ctx(rounds: int) -> SimpleNamespace:
    return SimpleNamespace(
        pool=None, account_id=1, stop=_RecordingStop(rounds),
        account=SimpleNamespace(name="acct"), poll_seconds=POLL_SECONDS,
    )


Loop = Callable[[SimpleNamespace], None]


def _run(
    monkeypatch, loop: Loop, module, attempt_name: str, outcomes: list[BaseException | None],
) -> tuple[list[float], SimpleNamespace]:
    """Run `loop` with one outcome per attempt (an error to raise, or `None`
    for an attempt that works). Returns the wait after each failure, in
    seconds, and the context."""
    ctx = _ctx(rounds=sum(o is not None for o in outcomes))
    remaining: Iterator[BaseException | None] = iter(outcomes)
    waits: list[float] = []

    def attempt(_ctx) -> None:
        try:
            outcome = next(remaining)
        except StopIteration:  # not an Exception the loop would swallow
            pytest.fail("tried again after the last planned attempt")
        if outcome is not None:
            raise outcome

    real_wait = reconnect.wait_reconnecting

    def wait(ctx, *, seconds: float, **kwargs) -> bool:
        waits.append(seconds)
        stopped = real_wait(ctx, seconds=seconds, **kwargs)
        ctx.stop.failures_waited += 1
        return stopped or ctx.stop.is_set()

    monkeypatch.setattr(module, attempt_name, attempt)
    monkeypatch.setattr(module, "wait_reconnecting", wait)
    monkeypatch.setattr(module, "HEARTBEAT_SECONDS", HEARTBEAT_S)
    loop(ctx)
    return waits, ctx


def _poll(monkeypatch, outcomes: list[BaseException | None]):
    # A pass that works is followed by the ordinary wait for the next one.
    monkeypatch.setattr(poller_mod, "_wait_between_passes", lambda ctx: False)
    return _run(monkeypatch, run_poll_loop, poller_mod, "_one_poll_pass", outcomes)


def _idle(monkeypatch, outcomes: list[BaseException | None]):
    return _run(monkeypatch, run_inbox_idle_loop, idle_mod, "_one_inbox_session", outcomes)


LOOPS = pytest.mark.parametrize("run", [_poll, _idle], ids=["poll", "idle"])
WORKER_KIND = {_poll: "poll", _idle: "idle"}


@LOOPS
def test_an_account_over_its_quota_is_tried_again_after_minutes(
    run, monkeypatch, beats,
) -> None:
    waits, _ = run(monkeypatch, [OVER_QUOTA] * 4)

    assert waits == [300, 600, 900, 900]
    assert waits[0] == QUOTA_BACKOFF_INITIAL_S and waits[-1] == QUOTA_BACKOFF_MAX_S


@LOOPS
def test_any_other_failure_is_retried_as_before(run, monkeypatch, beats) -> None:
    waits, _ = run(monkeypatch, [DROPPED] * 8)

    assert waits == [1, 2, 4, 8, 16, 32, 60, 60]


@LOOPS
def test_the_worker_keeps_beating_through_a_quota_wait(run, monkeypatch, beats) -> None:
    """`daemon status` calls a worker STALE after 120 s without a beat; a
    worker that is waiting on purpose must not look stuck."""
    _, ctx = run(monkeypatch, [OVER_QUOTA])

    assert max(ctx.stop.slices) <= HEARTBEAT_S
    assert sum(ctx.stop.slices) == QUOTA_BACKOFF_INITIAL_S
    waiting = [b for b in beats if b["state"] == "reconnecting"]
    assert len(waiting) == QUOTA_BACKOFF_INITIAL_S / HEARTBEAT_S
    assert all("[OVERQUOTA]" in b["last_error_msg"] for b in waiting)
    # Each worker has its own heartbeat row; beating the other's would leave
    # this one to go stale and overwrite the sibling's state.
    assert {b["worker_kind"] for b in waiting} == {WORKER_KIND[run]}
    assert {b["account_id"] for b in waiting} == {ctx.account_id}


@LOOPS
def test_a_quota_refusal_is_logged_in_one_line(run, monkeypatch, beats, caplog) -> None:
    with caplog.at_level(logging.INFO, logger="localmail"):
        run(monkeypatch, [OVER_QUOTA, DROPPED])

    refused, crashed = caplog.records
    assert refused.levelno == logging.WARNING and refused.exc_info is None
    assert "[OVERQUOTA]" in refused.getMessage() and "300 s" in refused.getMessage()
    assert crashed.levelno == logging.ERROR and crashed.exc_info is not None


def test_a_poll_pass_that_works_starts_the_quota_wait_over(monkeypatch, beats) -> None:
    waits, _ = _poll(monkeypatch, [OVER_QUOTA, OVER_QUOTA, None, OVER_QUOTA])

    assert waits == [300, 600, 300]


def _idle_waits(monkeypatch, failure: BaseException, *session_seconds: float) -> list[float]:
    """Waits between IDLE sessions that each hold so long, then fail."""
    now = 1000.0
    durations = iter(session_seconds)
    waits: list[float] = []

    def session(_ctx) -> None:
        nonlocal now
        held = next(durations, None)
        if held is None:  # not an Exception, so the loop cannot swallow it
            pytest.fail("reconnected without waiting")
        now += held
        raise failure

    def wait(ctx, *, seconds: float, **_kwargs) -> bool:
        waits.append(seconds)
        return len(waits) >= len(session_seconds)

    monkeypatch.setattr(idle_mod, "_one_inbox_session", session)
    monkeypatch.setattr(idle_mod, "wait_reconnecting", wait)
    monkeypatch.setattr(idle_mod, "time", SimpleNamespace(monotonic=lambda: now))
    run_inbox_idle_loop(_ctx(rounds=len(session_seconds)))
    return waits


HELD_S = MAX_BACKOFF_SECONDS + 1


def test_an_idle_session_that_held_starts_the_backoff_over(monkeypatch) -> None:
    """A session returns only on a stop, so a healthy one is known by how long
    it held. Without this, INBOX waited a minute after every drop from the
    seventh in the daemon's life on, however healthy it had been in between."""
    assert _idle_waits(monkeypatch, DROPPED, 0.0, 0.0, 0.0, HELD_S, 0.0) == [1, 2, 4, 1, 2]


def test_an_idle_session_that_held_starts_the_quota_wait_over(monkeypatch) -> None:
    assert _idle_waits(monkeypatch, OVER_QUOTA, 0.0, 0.0, HELD_S, 0.0) == [300, 600, 300, 600]


def test_an_idle_session_that_fails_at_once_keeps_backing_off(monkeypatch) -> None:
    assert _idle_waits(monkeypatch, OVER_QUOTA, *[0.0] * 4) == [300, 600, 900, 900]
