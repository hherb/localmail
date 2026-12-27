# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""`idle_wait.wait_for_idle`: the IDLE wait hears a stop, and notices a check
that came back empty before its time was up.

A fake clock and a scripted client, so nothing here sleeps. The same two
properties against a real `IMAPClient` are in `test_idle_connection.py`.
"""

from __future__ import annotations

import threading

import pytest

from imapclient.imapclient import _parse_untagged_response

from localmail.idle_wait import (
    EARLY_ENDINGS_TO_REPORT,
    EARLY_RETURN_SLACK_SECONDS,
    STOP_POLL_SECONDS,
    EarlyEndings,
    bye_text,
    wait_for_idle,
)

EXISTS = (1, b"EXISTS")
# A broken wait_for_idle can loop for ever on a clock that stands still.
MAX_CHECKS = 1000


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class _Imap:
    """idle_check() that takes `takes(timeout)` seconds of the fake clock."""

    def __init__(self, clock, *, takes=lambda timeout: timeout, on_check=None) -> None:
        self._clock = clock
        self._takes = takes
        self._on_check = on_check or (lambda n: [])
        self.timeouts: list[float] = []

    def idle_check(self, timeout: float) -> list:
        self.timeouts.append(timeout)
        assert len(self.timeouts) <= MAX_CHECKS, "wait_for_idle does not end"
        self._clock.now += self._takes(timeout)
        return self._on_check(len(self.timeouts))


def test_a_quiet_wait_lasts_the_whole_timeout_in_short_checks() -> None:
    clock = _Clock()
    imap = _Imap(clock)

    wait = wait_for_idle(imap, threading.Event(), timeout=30.0, clock=clock)

    assert wait.responses == []
    assert not wait.ended_early
    assert clock.now == pytest.approx(130.0)
    assert max(imap.timeouts) <= STOP_POLL_SECONDS


def test_the_stop_check_is_short() -> None:
    """A literal: every other assertion here compares the constant with itself."""
    assert STOP_POLL_SECONDS <= 2.0


def test_a_stop_is_noticed_after_at_most_one_check() -> None:
    clock = _Clock()
    stop = threading.Event()

    def stop_during_third(n: int) -> list:
        if n == 3:
            stop.set()
        return []

    imap = _Imap(clock, on_check=stop_during_third)
    wait = wait_for_idle(imap, stop, timeout=30.0, clock=clock)

    assert len(imap.timeouts) == 3
    assert not wait.ended_early


def test_a_notification_ends_the_wait_at_once() -> None:
    clock = _Clock()
    imap = _Imap(
        clock, takes=lambda t: 0.0, on_check=lambda n: [EXISTS] if n == 1 else []
    )

    wait = wait_for_idle(imap, threading.Event(), timeout=30.0, clock=clock)

    assert wait.responses == [EXISTS]
    assert not wait.ended_early
    assert len(imap.timeouts) == 1


def test_an_empty_answer_before_the_timeout_is_reported_not_retried() -> None:
    clock = _Clock()
    imap = _Imap(clock, takes=lambda t: 0.0)

    wait = wait_for_idle(imap, threading.Event(), timeout=30.0, clock=clock)

    assert wait.ended_early
    assert len(imap.timeouts) == 1


def test_a_check_ending_a_hair_early_is_not_an_early_return() -> None:
    """Clocks and timers round; that alone must not renew the IDLE."""
    clock = _Clock()
    imap = _Imap(clock, takes=lambda t: max(t - EARLY_RETURN_SLACK_SECONDS / 2, 0.01))

    wait = wait_for_idle(imap, threading.Event(), timeout=5.0, clock=clock)

    assert not wait.ended_early
    assert clock.now >= 105.0


# --- the server's BYE (#480) -------------------------------------------------


@pytest.mark.parametrize(
    ("line", "text"),
    [
        (b"* BYE Too many simultaneous connections. (Failure)",
         "Too many simultaneous connections. (Failure)"),
        (b"* BYE [UNAVAILABLE] Try 5 later", "[UNAVAILABLE] Try 5 later"),
        (b"* bye session expired", "session expired"),
        (b"* BYE caf\xc3\xa9 \xff", "caf\u00e9 \ufffd"),
        (b"* BYE", ""),
    ],
)
def test_bye_text_is_what_the_server_wrote(line, text) -> None:
    """imapclient hands a BYE over cut into tokens; parsed here by itself, so
    a change in its shape fails this test and not only the live daemon."""
    assert bye_text([EXISTS, _parse_untagged_response(line)]) == text


def test_other_responses_are_not_a_bye() -> None:
    fetch = (1, b"FETCH", (b"FLAGS", (b"BYE",)))
    assert bye_text([]) is None
    assert bye_text([EXISTS, (b"OK", b"BYE for now"), fetch, ()]) is None


# --- early endings that keep coming (#480) -----------------------------------


def test_a_run_of_early_endings_is_reported_once() -> None:
    endings = EarlyEndings()
    reported = [endings.observe(True) for _ in range(3 * EARLY_ENDINGS_TO_REPORT)]
    assert reported.index(True) == EARLY_ENDINGS_TO_REPORT - 1
    assert reported.count(True) == 1


def test_a_full_wait_starts_the_run_over() -> None:
    endings = EarlyEndings()
    for _ in range(EARLY_ENDINGS_TO_REPORT - 1):
        assert not endings.observe(True)
    assert not endings.observe(False)
    reported = [endings.observe(True) for _ in range(EARLY_ENDINGS_TO_REPORT)]
    assert reported == [False] * (EARLY_ENDINGS_TO_REPORT - 1) + [True]


def test_the_threshold_is_the_documented_one() -> None:
    assert EARLY_ENDINGS_TO_REPORT == 10
