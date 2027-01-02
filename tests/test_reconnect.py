# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The wait before a daemon worker reconnects: how long, and the wait itself."""

from __future__ import annotations

import imaplib
import logging
from types import SimpleNamespace

import pytest
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError

from localmail import reconnect
from localmail.reconnect import (
    BACKOFF_INITIAL_S,
    BACKOFF_MAX_S,
    QUOTA_BACKOFF_INITIAL_S,
    QUOTA_BACKOFF_MAX_S,
    ReconnectBackoff,
    heartbeat_slices,
    is_over_quota,
    report_failure,
    wait_reconnecting,
)

# What Gmail sent the DGX on 2 January 2027, as imaplib re-raised it.
GMAIL_REFUSAL = "[OVERQUOTA] Account exceeded command or bandwidth limits."
BEAT_EVERY_S = 30.0


def _as_raised_by_imaplib(command: str = "LIST") -> BaseException:
    """The refusal as the worker sees it: imaplib raises the BYE's text, then
    raises again with the command's name in front."""
    try:
        try:
            raise imaplib.IMAP4.abort(GMAIL_REFUSAL)
        except imaplib.IMAP4.abort as val:
            raise imaplib.IMAP4.abort(f"command: {command} => {val}")
    except imaplib.IMAP4.abort as exc:
        return exc


# --- is_over_quota -----------------------------------------------------------


@pytest.mark.parametrize("command", ["LIST", "SELECT", "FETCH"])
def test_the_refusal_gmail_sent_is_recognised(command: str) -> None:
    assert is_over_quota(_as_raised_by_imaplib(command))


@pytest.mark.parametrize(
    "exc",
    [
        imaplib.IMAP4.error("[OVERQUOTA] try later"),
        IMAPClientError("select failed: [overquota] slow down"),
        IMAPClientAbortError("[ALERT] Account exceeded command or bandwidth limits. (Failure)"),
    ],
    ids=["the response code alone", "the code in lower case", "the wording with no code"],
)
def test_the_code_or_gmail_s_wording_is_enough(exc: BaseException) -> None:
    assert is_over_quota(exc)


def test_a_refusal_wrapped_in_another_error_is_recognised() -> None:
    try:
        try:
            raise _as_raised_by_imaplib()
        except imaplib.IMAP4.abort as inner:
            raise RuntimeError("sync gave up") from inner
    except RuntimeError as exc:
        assert is_over_quota(exc)


@pytest.mark.parametrize(
    "exc",
    [
        imaplib.IMAP4.abort("socket error: EOF"),
        IMAPClientError("select failed: [NONEXISTENT] Unknown Mailbox"),
        OSError("dropped"),
        BrokenPipeError(32, "Broken pipe"),
        # A mail can carry the words; only the server's own errors count.
        ValueError(f"cannot parse subject {GMAIL_REFUSAL!r}"),
    ],
    ids=["a dropped connection", "another response code", "OSError", "a broken pipe",
         "the words outside an IMAP error"],
)
def test_other_failures_are_not_over_quota(exc: BaseException) -> None:
    assert not is_over_quota(exc)


def test_an_error_that_is_its_own_cause_ends_the_search() -> None:
    exc = OSError("dropped")
    exc.__cause__ = exc
    assert not is_over_quota(exc)


# --- ReconnectBackoff --------------------------------------------------------


def _waits(*over_quota: bool) -> list[float]:
    backoff = ReconnectBackoff()
    waits = []
    for refused in over_quota:
        wait_s, backoff = backoff.after_failure(over_quota=refused)
        waits.append(wait_s)
    return waits


def test_an_ordinary_failure_waits_as_it_always_did() -> None:
    assert _waits(*[False] * 8) == [1, 2, 4, 8, 16, 32, 60, 60]
    assert (BACKOFF_INITIAL_S, BACKOFF_MAX_S) == (1.0, 60.0)


def test_a_quota_refusal_waits_minutes_not_seconds() -> None:
    assert _waits(*[True] * 4) == [300, 600, 900, 900]
    assert (QUOTA_BACKOFF_INITIAL_S, QUOTA_BACKOFF_MAX_S) == (300.0, 900.0)


def test_the_first_quota_wait_is_longer_than_the_longest_ordinary_one() -> None:
    assert QUOTA_BACKOFF_INITIAL_S > BACKOFF_MAX_S


def test_each_kind_of_failure_keeps_its_own_place() -> None:
    """A dropped connection between two refusals says nothing about the quota,
    and a refusal proves the connection works."""
    assert _waits(True, False, True, False, True) == [300, 1, 600, 2, 900]


def test_a_new_backoff_starts_both_over() -> None:
    _, used = ReconnectBackoff().after_failure(over_quota=True)
    _, used = used.after_failure(over_quota=False)
    assert used != ReconnectBackoff()
    assert ReconnectBackoff().after_failure(over_quota=True)[0] == QUOTA_BACKOFF_INITIAL_S


# --- heartbeat_slices --------------------------------------------------------


@pytest.mark.parametrize(
    ("total_s", "expected"),
    [
        (1.0, [1.0]),
        (30.0, [30.0]),
        (32.0, [30.0, 2.0]),
        (60.0, [30.0, 30.0]),
        (95.0, [30.0, 30.0, 30.0, 5.0]),
        (0.0, []),
        (-5.0, []),
    ],
)
def test_a_wait_is_cut_into_pieces_no_longer_than_a_heartbeat(
    total_s: float, expected: list[float],
) -> None:
    assert heartbeat_slices(total_s, every_s=BEAT_EVERY_S) == expected


def test_the_pieces_add_up_to_the_wait() -> None:
    assert sum(heartbeat_slices(QUOTA_BACKOFF_MAX_S, every_s=BEAT_EVERY_S)) == QUOTA_BACKOFF_MAX_S


def test_a_heartbeat_interval_of_nothing_is_refused() -> None:
    with pytest.raises(ValueError, match="every_s"):
        heartbeat_slices(10.0, every_s=0.0)


# --- wait_reconnecting -------------------------------------------------------


class _Stop:
    """A stop event that records each wait and is set from the `set_at`-th on."""

    def __init__(self, set_at: int | None = None) -> None:
        self.waits: list[float] = []
        self._set_at = set_at

    def is_set(self) -> bool:
        return self._set_at is not None and len(self.waits) >= self._set_at

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        return self.is_set()


@pytest.fixture
def beats(monkeypatch) -> list[dict]:
    recorded: list[dict] = []
    monkeypatch.setattr(reconnect, "safe_heartbeat", lambda pool, **k: recorded.append(k))
    return recorded


def _ctx(stop: _Stop) -> SimpleNamespace:
    return SimpleNamespace(pool=None, account_id=7, stop=stop)


def test_a_long_wait_beats_before_every_piece(beats: list[dict]) -> None:
    stop = _Stop()

    stopped = wait_reconnecting(
        _ctx(stop), worker_kind="poll", seconds=95.0, error="refused", every_s=BEAT_EVERY_S,
    )

    assert not stopped
    assert stop.waits == [30.0, 30.0, 30.0, 5.0]
    assert beats == [
        {"worker_kind": "poll", "account_id": 7, "state": "reconnecting",
         "last_error_msg": "refused"},
    ] * 4


def test_a_stop_ends_the_wait_at_once(beats: list[dict]) -> None:
    stop = _Stop(set_at=2)

    stopped = wait_reconnecting(
        _ctx(stop), worker_kind="idle", seconds=900.0, error="refused", every_s=BEAT_EVERY_S,
    )

    assert stopped
    assert stop.waits == [30.0, 30.0]
    assert len(beats) == 2


def test_the_reason_is_recorded_even_when_there_is_nothing_to_wait(beats: list[dict]) -> None:
    stop = _Stop()

    stopped = wait_reconnecting(
        _ctx(stop), worker_kind="poll", seconds=0.0, error="refused", every_s=BEAT_EVERY_S,
    )

    assert not stopped
    assert stop.waits == []
    assert [b["last_error_msg"] for b in beats] == ["refused"]


# --- report_failure ----------------------------------------------------------


def _report(caplog, exc: BaseException, wait_s: float) -> logging.LogRecord:
    log = logging.getLogger("localmail.test_reconnect")
    with caplog.at_level(logging.INFO, logger=log.name):
        try:
            raise exc
        except type(exc) as caught:
            report_failure(log, what="poll pass", account_name="acct", exc=caught, wait_s=wait_s)
    (record,) = caplog.records
    return record


def test_a_quota_refusal_is_one_warning_without_a_traceback(caplog) -> None:
    record = _report(caplog, _as_raised_by_imaplib(), 600.0)

    assert record.levelno == logging.WARNING
    assert record.exc_info is None
    text = record.getMessage()
    assert "acct" in text and "poll pass" in text
    assert "600 s" in text
    assert GMAIL_REFUSAL in text


def test_any_other_failure_keeps_its_traceback_and_its_wording(caplog) -> None:
    record = _report(caplog, OSError("dropped"), 4.0)

    assert record.levelno == logging.ERROR
    assert record.exc_info is not None
    assert record.getMessage() == "poll pass crashed for acct"
