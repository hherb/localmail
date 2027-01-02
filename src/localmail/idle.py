# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""IMAP IDLE loop for an account's INBOX.

One connection per account is kept open and in IDLE state. New-mail
notifications from the server cause an immediate incremental sync; otherwise
INBOX is synced and IDLE re-issued every `idle_renew_seconds`.

RFC 2177 lets a server end an IDLE after 29 minutes (`RFC2177_IDLE_LIMIT_S`),
so renew well inside it rather than at it; a renewal is DONE, a sync and IDLE
on the same connection. The network path drops a silent TCP flow much
sooner than that (#416); TCP keepalive in `imap_client` is what keeps
the connection itself alive between renewals.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .heartbeat import safe_heartbeat
from .idle_wait import (
    EARLY_ENDINGS_TO_REPORT,
    EarlyEndings,
    bye_text,
    unread_bye_text,
    wait_for_idle,
)
from .imap_client import open_connection
from .reconnect import (
    BACKOFF_MAX_S,
    ReconnectBackoff,
    is_over_quota,
    report_failure,
    wait_reconnecting,
)
from .sync import sync_mailbox, upsert_mailbox
from .worker import WorkerContext

log = logging.getLogger(__name__)

INBOX = "INBOX"
HEARTBEAT_SECONDS = 30
RENEW_GUARD_SECONDS = 5
MAX_BACKOFF_SECONDS = BACKOFF_MAX_S
# On a stop or after a BYE, how long to wait for each reply to what is still sent
# (an IDLE, the closing DONE, LOGOUT). `imap_timeout_s` (60 s) would outlast the
# daemon's 30 s shutdown grace, and hold back the report of a BYE.
STOP_REPLY_SECONDS = 5.0
RFC2177_IDLE_LIMIT_S = 29 * 60  # RFC 2177: a server may end an IDLE after this


class ServerSaidBye(ConnectionError):
    """The server sent a BYE during an IDLE; the message carries its text."""


def _said_bye(imap: Any, text: str) -> ServerSaidBye:
    """The error for a BYE. Nothing more will be answered on this connection, so
    the closing DONE and LOGOUT get the short timeout too."""
    imap.socket().settimeout(STOP_REPLY_SECONDS)
    return ServerSaidBye(
        f"server closed the connection during IDLE: {text or 'no reason given'}"
    )


def run_inbox_idle_loop(ctx: WorkerContext) -> None:
    """Long-running loop: open IMAP, run an IDLE session, reconnect on failure.

    The wait before a reconnect is `reconnect`'s: seconds for a dropped
    connection, minutes when the server says the account is over its quota."""
    backoff = ReconnectBackoff()
    while not ctx.stop.is_set():
        started = time.monotonic()
        try:
            _one_inbox_session(ctx)
        except Exception as exc:
            # A session returns only on a stop, so a healthy one is known by how
            # long it held. One that drops at once must keep backing off.
            if time.monotonic() - started > MAX_BACKOFF_SECONDS:
                backoff = ReconnectBackoff()
            wait_s, backoff = backoff.after_failure(over_quota=is_over_quota(exc))
            report_failure(log, what="inbox-idle session", account_name=ctx.account.name,
                           exc=exc, wait_s=wait_s)
            if wait_reconnecting(ctx, worker_kind="idle", seconds=wait_s,
                                 error=str(exc), every_s=HEARTBEAT_SECONDS):
                break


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

        _start_idle(ctx, imap)
        safe_heartbeat(ctx.pool, worker_kind="idle",
                       account_id=ctx.account_id, state="idle")
        try:
            renew_at = time.monotonic() + ctx.idle_renew_seconds
            early_endings = EarlyEndings()
            while not ctx.stop.is_set():
                renew_at = _idle_step(ctx, imap, account_id, renew_at, early_endings)
        finally:
            _end_idle(ctx, imap)


def _start_idle(ctx: WorkerContext, imap: Any) -> None:
    """Issue IDLE. A stop may just have ended the sync before it: `_end_idle`
    still needs an IDLE to end, but the reply is not waited for beyond the grace."""
    if ctx.stop.is_set():
        imap.socket().settimeout(STOP_REPLY_SECONDS)
    imap.idle()


def _end_idle(ctx: WorkerContext, imap: Any) -> None:
    """Best-effort DONE before the connection closes. On a stop it also shortens
    the socket timeout, for this reply and for the LOGOUT that follows."""
    stopping = ctx.stop.is_set()
    try:
        if stopping:
            imap.socket().settimeout(STOP_REPLY_SECONDS)
        imap.idle_done()
    except Exception as exc:
        # Otherwise the caller is already reporting why the session ended.
        if stopping:
            log.warning("%s: closing INBOX without the server's reply to DONE: %s",
                        ctx.account.name, exc)


def _idle_step(
    ctx: WorkerContext,
    imap: Any,
    account_id: int,
    renew_at: float,
    early_endings: EarlyEndings,
) -> float:
    """Wait briefly for IDLE notifications. If any came, if the renewal deadline
    is reached, or if the wait ended early, sync INBOX and re-issue IDLE (a
    connection the server closed raises here and is reopened by the caller).
    A BYE raises `ServerSaidBye`. `early_endings` belongs to the connection.
    Return the next renewal deadline (monotonic timestamp)."""
    safe_heartbeat(ctx.pool, worker_kind="idle",
                   account_id=ctx.account_id, state="idle")
    budget = max(1.0, renew_at - time.monotonic())
    wait = wait_for_idle(
        imap, ctx.stop, timeout=float(min(HEARTBEAT_SECONDS, budget))
    )

    if ctx.stop.is_set():
        return renew_at

    # Before the DONE below: it would fail with an EOF, and the log would blame
    # the network for what the server did on purpose.
    bye = bye_text(wait.responses)
    if bye is not None:
        raise _said_bye(imap, bye)

    if early_endings.observe(wait.ended_early):
        log.warning(
            "%s: %d IDLE waits in a row ended early with nothing announced; "
            "INBOX is synced after each, so mail is not missed, but something "
            "keeps waking the connection",
            ctx.account.name, EARLY_ENDINGS_TO_REPORT,
        )

    renewal_due = time.monotonic() >= renew_at - RENEW_GUARD_SECONDS
    if not (wait.responses or wait.ended_early or renewal_due):
        return renew_at

    try:
        imap.idle_done()
    except Exception as exc:
        # The BYE may come only now, just after the wait or in the reply to DONE.
        if (bye := unread_bye_text(imap)) is not None:
            raise _said_bye(imap, bye) from exc
        raise
    # Sync even when nothing was announced: imapclient discards an EXISTS that
    # comes in the reply to a sync command, and the poll thread skips INBOX. A
    # renewal is then the only thing that finds that mail.
    safe_heartbeat(ctx.pool, worker_kind="idle",
                   account_id=ctx.account_id, state="syncing",
                   current_folder=INBOX)
    _sync_inbox(ctx, imap, account_id)
    _start_idle(ctx, imap)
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
            should_stop=ctx.stop.is_set,
        )
    if n:
        log.info("idle sync of %s/INBOX: +%d", ctx.account.name, n)
    return n
