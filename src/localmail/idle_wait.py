# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Waiting inside an IMAP IDLE without going deaf to a stop, or to a hang-up.

imapclient's `idle_check(timeout)` has two properties the IDLE loop must not
inherit:

* It blocks for the whole timeout, whatever the stop event says. A 30 s wait
  made every daemon stop, and every account respawn, take up to 30 s, which is
  all of the default `shutdown_grace_seconds`. So the wait is cut into checks
  of `STOP_POLL_SECONDS`.
* It swallows the EOF of a connection the server closed and returns `[]` at
  once. Taken for a quiet wait, that made the loop spin without a pause, writing
  a heartbeat each round, until the next renewal, with nothing logged and no new
  mail noticed. So an empty answer that comes before its time is reported as
  `ended_early`.

`ended_early` is not proof of a dead connection: over TLS a record carrying no
application data wakes the socket too. The caller answers it by renewing the
IDLE, which raises on a dead connection and costs one INBOX sync on a live one.
`EarlyEndings` says when that has gone on for long enough to be worth a line.

`bye_text` is for the caller too: a server hanging up during an IDLE may give
its reason in a BYE, which `idle_check` returns like any other notification (#480).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

# Longest an IDLE wait goes without looking at the stop event.
STOP_POLL_SECONDS = 1.0
# How much sooner than asked an empty check may end and still count as a full
# wait: a margin for clock and timer rounding.
EARLY_RETURN_SLACK_SECONDS = 0.05
# Early endings in a row on one connection before they are reported. A live
# connection may have the odd one; this many means something keeps waking it.
EARLY_ENDINGS_TO_REPORT = 10


@dataclass(frozen=True)
class IdleWait:
    """What one wait saw. `ended_early` is only ever set without responses."""

    responses: list[Any]
    ended_early: bool = False


class EarlyEndings:
    """Counts waits that ended early one after another on one connection."""

    def __init__(self) -> None:
        self._run = 0

    def observe(self, ended_early: bool) -> bool:
        """Note one wait. True exactly once per run of early endings: when it
        reaches `EARLY_ENDINGS_TO_REPORT`. Any other wait ends the run."""
        self._run = self._run + 1 if ended_early else 0
        return self._run == EARLY_ENDINGS_TO_REPORT


def bye_text(responses: Sequence[Any]) -> str | None:
    """The text of the first BYE among parsed IDLE responses, or None if there
    is none. imapclient cuts the line into tokens (numbers become ints, a
    parenthesis a nested tuple), so it is put together again here."""
    for response in responses:
        if response and _token_text(response[0]).upper() == "BYE":
            return " ".join(_token_text(token) for token in response[1:])
    return None


def unread_bye_text(imap: Any) -> str | None:
    """The text of a BYE that came with a reply the client failed on, or None.
    imapclient drops that reply, but the imaplib object inside it keeps the line."""
    client = getattr(imap, "_imap", None)
    lines = getattr(client, "untagged_responses", {}).get("BYE")
    return _token_text(lines[-1]) if lines else None


def _token_text(token: Any) -> str:
    if isinstance(token, bytes):
        return token.decode("utf-8", "replace")
    if isinstance(token, tuple):
        return f"({' '.join(_token_text(t) for t in token)})"
    return str(token)


def wait_for_idle(
    imap: Any,
    stop: threading.Event,
    *,
    timeout: float,
    clock: Callable[[], float] = time.monotonic,
) -> IdleWait:
    """Wait up to `timeout` seconds for an IDLE response, or until `stop`."""
    deadline = clock() + timeout
    while not stop.is_set():
        started = clock()
        remaining = deadline - started
        if remaining <= 0:
            break
        check = min(STOP_POLL_SECONDS, remaining)
        responses = imap.idle_check(timeout=check) or []
        if responses:
            return IdleWait(responses)
        if clock() - started < check - EARLY_RETURN_SLACK_SECONDS:
            return IdleWait([], ended_early=True)
    return IdleWait([])
