# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""IMAP IDLE loop for an account's INBOX.

One connection per account is kept open and in IDLE state. New-mail
notifications from the server cause an immediate incremental sync; otherwise
IDLE is re-issued every `idle_renew_seconds`.

RFC 2177 lets a server end an IDLE after 29 minutes (`RFC2177_IDLE_LIMIT_S`),
so renew well inside it rather than at it; a renewal is one DONE/IDLE round
trip on the same connection. The network path drops a silent TCP flow much
sooner than that (#416); TCP keepalive in `imap_client` is what keeps
the connection itself alive between renewals.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .heartbeat import safe_heartbeat
from .idle_wait import wait_for_idle
from .imap_client import open_connection
from .sync import sync_mailbox, upsert_mailbox
from .worker import WorkerContext

log = logging.getLogger(__name__)

INBOX = "INBOX"
HEARTBEAT_SECONDS = 30
RENEW_GUARD_SECONDS = 5
RFC2177_IDLE_LIMIT_S = 29 * 60  # RFC 2177: a server may end an IDLE after this


def run_inbox_idle_loop(ctx: WorkerContext) -> None:
    """Long-running loop: open IMAP, run an IDLE session, reconnect on failure."""
    backoff = 1.0
    while not ctx.stop.is_set():
        try:
            _one_inbox_session(ctx)
            backoff = 1.0
        except Exception as exc:
            log.exception("inbox-idle session crashed for %s", ctx.account.name)
            safe_heartbeat(ctx.pool, worker_kind="idle",
                           account_id=ctx.account_id, state="reconnecting",
                           last_error_msg=str(exc))
            if ctx.stop.wait(backoff):
                break
            backoff = min(backoff * 2, 60.0)


def _one_inbox_session(ctx: WorkerContext) -> None:
    """One full lifecycle of an IDLE-on-INBOX session. Returns when stop is set
    or when the IDLE call raises (caller retries with backoff)."""
    with open_connection(
        ctx.account,
        ssl=ctx.ssl,
        gmail_client_secrets=ctx.gmail_client_secrets,
        timeout=ctx.imap_timeout_s,
    ) as imap:
        safe_heartbeat(ctx.pool, worker_kind="idle",
                       account_id=ctx.account_id, state="connecting")
        account_id, mailbox = _ensure_inbox_row(ctx)
        imap.select_folder(INBOX)

        # Catch up on anything that arrived while the daemon was down.
        _sync_inbox(ctx, imap, account_id)

        imap.idle()
        safe_heartbeat(ctx.pool, worker_kind="idle",
                       account_id=ctx.account_id, state="idle")
        try:
            renew_at = time.monotonic() + ctx.idle_renew_seconds
            while not ctx.stop.is_set():
                renew_at = _idle_step(ctx, imap, account_id, renew_at)
        finally:
            try:
                imap.idle_done()
            except Exception:
                pass


def _idle_step(ctx: WorkerContext, imap: Any, account_id: int, renew_at: float) -> float:
    """Wait briefly for IDLE notifications, then re-issue IDLE if any came, if
    the renewal deadline is reached, or if the wait ended early (a connection
    the server closed raises here and is reopened by the caller). Return the
    next renewal deadline (monotonic timestamp)."""
    safe_heartbeat(ctx.pool, worker_kind="idle",
                   account_id=ctx.account_id, state="idle")
    budget = max(1.0, renew_at - time.monotonic())
    wait = wait_for_idle(
        imap, ctx.stop, timeout=float(min(HEARTBEAT_SECONDS, budget))
    )

    if ctx.stop.is_set():
        return renew_at

    renewal_due = time.monotonic() >= renew_at - RENEW_GUARD_SECONDS
    if not (wait.responses or wait.ended_early or renewal_due):
        return renew_at

    # The server may announce mail along with its reply to DONE.
    _text, late_responses = imap.idle_done()
    if wait.responses or late_responses:
        safe_heartbeat(ctx.pool, worker_kind="idle",
                       account_id=ctx.account_id, state="syncing",
                       current_folder=INBOX)
        _sync_inbox(ctx, imap, account_id)
    imap.idle()
    return time.monotonic() + ctx.idle_renew_seconds


def _ensure_inbox_row(ctx: WorkerContext):
    with ctx.pool.connection() as conn:
        mailbox = upsert_mailbox(
            conn, account_id=ctx.account_id, name=INBOX, delimiter=None, flags=[]
        )
        conn.commit()
    return ctx.account_id, mailbox


def _sync_inbox(ctx: WorkerContext, imap: Any, account_id: int) -> int:
    with ctx.pool.connection() as conn:
        mailbox = upsert_mailbox(
            conn, account_id=account_id, name=INBOX, delimiter=None, flags=[]
        )
        conn.commit()
        n = sync_mailbox(
            conn,
            imap,
            account_id=account_id,
            mailbox=mailbox,
            attachments_root=ctx.attachments_root,
            max_body_fetch_hold_s=ctx.max_body_fetch_hold_s,
        )
    if n:
        log.info("idle sync of %s/INBOX: +%d", ctx.account.name, n)
    return n
