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
  once. Taken for a quiet wait, that made the loop spin (~230,000 rounds a
  second, each with a heartbeat write) until the next renewal, with nothing
  logged and no new mail noticed. So an empty answer that comes before its time
  is reported as `ended_early`.

`ended_early` is not proof of a dead connection: over TLS a record carrying no
application data wakes the socket too. The caller answers it by renewing the
IDLE, which raises on a dead connection and costs one round trip on a live one.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# Longest the IDLE thread goes without looking at its stop event.
STOP_POLL_SECONDS = 1.0
# How much sooner than asked an empty check may end and still count as a full
# wait. Covers imapclient truncating its timeout to whole milliseconds.
EARLY_RETURN_SLACK_SECONDS = 0.05


@dataclass(frozen=True)
class IdleWait:
    """What one wait saw. `ended_early` is only ever set without responses."""

    responses: list[Any]
    ended_early: bool = False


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
