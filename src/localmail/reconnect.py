# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The wait before a per-account daemon worker reconnects.

The IDLE and the poll worker share it. A failure is one of two kinds, and each
kind has its own backoff:

- **Anything else than a quota refusal** (a dropped connection, a timeout, a
  bug): 1 s doubling to 60 s, as both loops always did.
- **The server answers that the account is over its quota**: 5 min doubling to
  15 min. Gmail sends ``BYE [OVERQUOTA] Account exceeded command or bandwidth
  limits.`` to the first command after a login that itself succeeds, and went
  on doing so for about half an hour at a time for one account on the DGX
  (2 January 2027). At the ordinary 60 s that was one login a minute against
  an account already over its limit, 364 poll passes in 15 hours, each logged
  with two tracebacks.

The wait re-beats the worker's heartbeat, so a worker that waits on purpose
does not read as ``STALE`` in ``daemon status``.
"""

from __future__ import annotations

import imaplib
import logging
from dataclasses import dataclass, replace

from .heartbeat import WorkerKind, safe_heartbeat
from .retry import next_backoff
from .worker import WorkerContext

BACKOFF_INITIAL_S = 1.0
BACKOFF_MAX_S = 60.0
# The first quota wait is already past the ordinary ceiling: a refusal that
# lasts half an hour is not worth a second login within the minute.
QUOTA_BACKOFF_INITIAL_S = 300.0
# A ceiling of 15 min bounds how long mail waits once the quota is back, at
# about 100 logins a day for each worker while it is not.
QUOTA_BACKOFF_MAX_S = 900.0
BACKOFF_FACTOR = 2.0

# RFC 5530's response code for "over quota", as it appears in the error text.
OVER_QUOTA_RESPONSE_CODE = "[overquota]"
# Gmail's wording, matched on its own because a server need not send the code.
OVER_QUOTA_WORDING = "exceeded command or bandwidth limits"


def is_over_quota(exc: BaseException) -> bool:
    """Pure: whether ``exc``, or an error it was raised from, is the IMAP
    server saying the account is over its quota.

    Only IMAP errors count (``imaplib.IMAP4.error`` and its subclasses, which
    imapclient's errors are), so the same words in a mail being parsed do not.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, imaplib.IMAP4.error):
            text = str(current).lower()
            if OVER_QUOTA_RESPONSE_CODE in text or OVER_QUOTA_WORDING in text:
                return True
        current = current.__cause__ or current.__context__
    return False


@dataclass(frozen=True)
class ReconnectBackoff:
    """Where a worker stands in each of the two backoffs. A new one starts both
    over; a worker makes one when an attempt did its work."""

    ordinary_s: float = BACKOFF_INITIAL_S
    quota_s: float = QUOTA_BACKOFF_INITIAL_S

    def after_failure(self, *, over_quota: bool) -> tuple[float, ReconnectBackoff]:
        """Pure: the wait for this failure, and the state for the next one.

        The two kinds do not advance each other: a dropped connection says
        nothing about the quota, and a refusal proves the connection works.
        """
        if over_quota:
            grown = next_backoff(self.quota_s, factor=BACKOFF_FACTOR, max_s=QUOTA_BACKOFF_MAX_S)
            return self.quota_s, replace(self, quota_s=grown)
        grown = next_backoff(self.ordinary_s, factor=BACKOFF_FACTOR, max_s=BACKOFF_MAX_S)
        return self.ordinary_s, replace(self, ordinary_s=grown)


def heartbeat_slices(total_s: float, *, every_s: float) -> list[float]:
    """Pure: ``total_s`` cut into waits of at most ``every_s``, in order. Empty
    when there is nothing to wait."""
    if every_s <= 0:
        raise ValueError(f"every_s must be positive, not {every_s}")
    slices: list[float] = []
    remaining = total_s
    while remaining > 0:
        piece = min(every_s, remaining)
        slices.append(piece)
        remaining -= piece
    return slices


def report_failure(
    log: logging.Logger, *, what: str, account_name: str, exc: BaseException, wait_s: float,
) -> None:
    """Log a failed attempt. Call it from the ``except`` block.

    A quota refusal is one WARNING without a traceback: the server's answer is
    the whole story, and the stack to it is the same every time. Anything else
    keeps its ERROR and its traceback.
    """
    if is_over_quota(exc):
        log.warning(
            "%s for %s refused, the account is over its quota; next attempt in %.0f s (%s)",
            what, account_name, wait_s, exc,
        )
        return
    log.exception("%s crashed for %s", what, account_name)


def wait_reconnecting(
    ctx: WorkerContext, *, worker_kind: WorkerKind, seconds: float, error: str, every_s: float,
) -> bool:
    """Wait ``seconds`` before the next attempt, recording a ``reconnecting``
    heartbeat with ``error`` at the start and again every ``every_s``.

    Returns True when the stop event ended the wait (the caller should leave
    its loop). The pieces are counted down, not read off a clock, so the wait
    is the sum of what the stop event was asked for.
    """
    slices = heartbeat_slices(seconds, every_s=every_s)
    for piece in slices or [0.0]:
        safe_heartbeat(ctx.pool, worker_kind=worker_kind, account_id=ctx.account_id,
                       state="reconnecting", last_error_msg=error)
        if piece and ctx.stop.wait(piece):
            return True
    return False
