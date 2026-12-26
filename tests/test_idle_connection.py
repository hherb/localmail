# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The IDLE loop, mostly over a real `IMAPClient` and a real socket.

`FakeIMAPClient` cannot show the first two defects pinned here, because both
are in how imapclient waits: `idle_check` blocks for its whole timeout whatever the stop
event says, and it swallows the EOF of a closed connection and returns `[]`.
"""

from __future__ import annotations

import contextlib
import socket
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from imapclient import IMAPClient

from localmail import idle as idle_mod
from localmail.config import DaemonConfig
from localmail.idle_wait import EARLY_ENDINGS_TO_REPORT, EarlyEndings
from localmail.idle import (
    HEARTBEAT_SECONDS,
    MAX_BACKOFF_SECONDS,
    STOP_REPLY_SECONDS,
    _idle_step,
    _one_inbox_session,
    run_inbox_idle_loop,
)

CLIENT_TIMEOUT_S = 5.0
STOP_AFTER_S = 0.2
# Far above one stop check, far below the full wait the old code made.
PROMPT_S = HEARTBEAT_SECONDS / 3
FAR_RENEWAL_S = 600.0


class _Server:
    """Just enough IMAP to log in and IDLE."""

    def __init__(
        self, *, drop_after_idle: bool = False, late: bytes = b"",
        ignore_done: bool = False, bye: bytes | None = None,
    ) -> None:
        self._drop = drop_after_idle
        self._bye = bye  # sent during the IDLE, then the connection is closed
        self._ignore_done = ignore_done
        self._late = late  # sent with the reply to DONE
        self.idles = 0
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self) -> None:
        self._sock.close()

    def _serve(self) -> None:
        # A client that hangs up mid-reply is how a test ends, not a failure,
        # and an exception here would be reported against some later test.
        with contextlib.suppress(OSError):
            self._serve_one()

    def _serve_one(self) -> None:
        conn, _ = self._sock.accept()
        with conn, conn.makefile("rwb") as stream:

            def send(line: bytes) -> None:
                stream.write(line + b"\r\n")
                stream.flush()

            send(b"* OK [CAPABILITY IMAP4rev1 IDLE] ready")
            while line := stream.readline():
                tag, _, command = line.strip().partition(b" ")
                if command == b"CAPABILITY":
                    send(b"* CAPABILITY IMAP4rev1 IDLE")
                elif command == b"IDLE":
                    self.idles += 1
                    send(b"+ idling")
                    if self._bye is not None:
                        send((b"* BYE " + self._bye).rstrip())
                    if self._drop or self._bye is not None:
                        conn.shutdown(socket.SHUT_RDWR)
                        return
                    stream.readline()  # DONE
                    if self._ignore_done:
                        stream.readline()  # until the client hangs up
                        return
                    if self._late:
                        send(self._late)
                send(tag + b" OK done")


@pytest.fixture
def connect(monkeypatch) -> Iterator:
    monkeypatch.setattr(idle_mod, "safe_heartbeat", lambda *a, **k: None)
    servers: list[_Server] = []
    clients: list[IMAPClient] = []

    def _connect(**kwargs) -> tuple[_Server, IMAPClient]:
        server = _Server(**kwargs)
        servers.append(server)
        client = IMAPClient(
            "127.0.0.1", port=server.port, ssl=False, timeout=CLIENT_TIMEOUT_S
        )
        clients.append(client)
        client.login("user", "pw")
        client.idle()
        return server, client

    yield _connect
    for client in clients:
        client.shutdown()
    for server in servers:
        server.close()


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        pool=None, account_id=1, stop=threading.Event(),
        idle_renew_seconds=FAR_RENEWAL_S, account=SimpleNamespace(name="acct"),
        ssl=False, gmail_client_secrets=None, imap_timeout_s=CLIENT_TIMEOUT_S,
    )


def test_a_stop_during_idle_ends_the_step_promptly(connect) -> None:
    _server, client = connect()
    ctx = _ctx()
    timer = threading.Timer(STOP_AFTER_S, ctx.stop.set)
    timer.start()
    started = time.monotonic()

    _idle_step(ctx, client, 1, started + FAR_RENEWAL_S, EarlyEndings())

    assert ctx.stop.is_set()
    assert time.monotonic() - started < PROMPT_S


def test_a_connection_the_server_closed_raises_instead_of_spinning(connect) -> None:
    """Without a BYE, the old step returned at once, for ever: no error, no
    reconnect until the renewal, and a heartbeat write each time round."""
    _server, client = connect(drop_after_idle=True)

    with pytest.raises((client.AbortError, OSError)):
        _idle_step(_ctx(), client, 1, time.monotonic() + FAR_RENEWAL_S, EarlyEndings())


@pytest.mark.parametrize(
    ("bye", "reason"),
    [
        (b"Too many simultaneous connections", "Too many simultaneous connections"),
        (b"", "no reason given"),
    ],
)
def test_the_server_s_reason_for_hanging_up_is_reported(connect, bye, reason) -> None:
    """It was taken for new mail, and the log blamed the network: the DONE that
    followed failed with `socket error: EOF`."""
    _server, client = connect(bye=bye)

    with pytest.raises(ConnectionError, match=reason):
        _idle_step(
            _ctx(), client, 1, time.monotonic() + FAR_RENEWAL_S, EarlyEndings()
        )


@pytest.fixture
def synced(monkeypatch) -> list[int]:
    accounts: list[int] = []
    monkeypatch.setattr(
        idle_mod, "_sync_inbox", lambda ctx, imap, aid: accounts.append(aid)
    )
    return accounts


def test_mail_announced_with_the_reply_to_done_is_synced(connect, synced) -> None:
    """A renewal ends the IDLE, and the server may announce mail as it does."""
    server, client = connect(late=b"* 1 EXISTS")

    _idle_step(_ctx(), client, 7, time.monotonic(), EarlyEndings())  # renewal due

    assert synced == [7]
    assert server.idles == 2


def test_a_renewal_syncs_mail_nobody_announced(connect, synced) -> None:
    """imapclient discards an EXISTS that arrives in the reply to a command of
    the previous sync, and polling skips INBOX, so nothing else would fetch it."""
    server, client = connect()

    _idle_step(_ctx(), client, 7, time.monotonic(), EarlyEndings())  # renewal due

    assert synced == [7]
    assert server.idles == 2


class _WokenForNothing:
    """A live connection whose socket wakes with no IDLE response in it, as a
    TLS record without application data does."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def idle_check(self, timeout: float) -> list:  # noqa: ARG002
        return []

    def idle_done(self) -> tuple[bytes, list]:
        self.calls.append("done")
        return b"", []

    def idle(self) -> None:
        self.calls.append("idle")


def test_an_early_wake_on_a_live_connection_renews_it(connect, synced) -> None:
    imap = _WokenForNothing()
    before = time.monotonic()

    renew_at = _idle_step(_ctx(), imap, 1, before + 1.0, EarlyEndings())

    assert imap.calls == ["done", "idle"]
    assert renew_at >= before + FAR_RENEWAL_S


def test_a_session_woken_for_nothing_again_and_again_says_so_once(
    synced, monkeypatch, caplog,
) -> None:
    """Each wake costs a renewal and an INBOX sync, and nothing used to show it."""
    monkeypatch.setattr(idle_mod, "safe_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(idle_mod, "_ensure_inbox_row", lambda ctx: (1, None))
    ctx = _ctx()

    class _Imap(_WokenForNothing):
        def select_folder(self, name: str) -> None: ...

        def idle_check(self, timeout: float) -> list:
            if len(synced) > 2 * EARLY_ENDINGS_TO_REPORT:
                ctx.stop.set()
            return super().idle_check(timeout)

    monkeypatch.setattr(
        idle_mod, "open_connection", lambda *a, **k: contextlib.nullcontext(_Imap())
    )
    _one_inbox_session(ctx)

    woken = [r for r in caplog.records if "ended early" in r.getMessage()]
    assert len(woken) == 1
    assert woken[0].levelname == "WARNING"
    assert "acct" in woken[0].getMessage()


def test_a_stop_with_mail_pending_does_not_start_a_sync(connect, synced) -> None:
    ctx = _ctx()

    class _StopsWithMail(_WokenForNothing):
        def idle_check(self, timeout: float) -> list:  # noqa: ARG002
            ctx.stop.set()
            return [(1, b"EXISTS")]

    imap = _StopsWithMail()
    _idle_step(ctx, imap, 1, time.monotonic() + FAR_RENEWAL_S, EarlyEndings())

    assert imap.calls == []
    assert synced == []


def test_a_stop_does_not_wait_out_a_server_that_ignores_done(
    connect, synced, monkeypatch, caplog,
) -> None:
    """The final DONE was bounded by `imap_timeout_s`, twice the shutdown grace."""
    monkeypatch.setattr(idle_mod, "STOP_REPLY_SECONDS", 0.2)
    monkeypatch.setattr(idle_mod, "_ensure_inbox_row", lambda ctx: (1, None))
    _server, client = connect(ignore_done=True)
    monkeypatch.setattr(client, "select_folder", lambda name: {})
    monkeypatch.setattr(client, "idle", lambda: None)  # `connect` already did
    monkeypatch.setattr(
        idle_mod, "open_connection", lambda *a, **k: contextlib.nullcontext(client)
    )
    ctx = _ctx()
    ctx.stop.set()
    started = time.monotonic()

    _one_inbox_session(ctx)

    assert time.monotonic() - started < CLIENT_TIMEOUT_S / 2
    assert "acct" in caplog.text


def test_the_final_done_fits_well_inside_the_shutdown_grace() -> None:
    assert STOP_REPLY_SECONDS <= DaemonConfig().shutdown_grace_seconds / 3


# --- reconnecting ------------------------------------------------------------


class _RecordingStop:
    """A stop event that notes each backoff and sets itself after `rounds`."""

    def __init__(self, rounds: int) -> None:
        self.waits: list[float] = []
        self._rounds = rounds

    def is_set(self) -> bool:
        return len(self.waits) >= self._rounds

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        return self.is_set()


def _backoffs(monkeypatch, *session_seconds: float) -> list[float]:
    """Waits between sessions that each last so long, then crash."""
    now = 1000.0
    durations = iter(session_seconds)

    def session(ctx) -> None:
        nonlocal now
        held = next(durations, None)
        if held is None:  # not an Exception, so the loop cannot swallow it
            pytest.fail("reconnected without waiting")
        now += held
        raise OSError("dropped")

    monkeypatch.setattr(idle_mod, "safe_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(idle_mod, "_one_inbox_session", session)
    monkeypatch.setattr(idle_mod, "time", SimpleNamespace(monotonic=lambda: now))
    ctx = _ctx()
    ctx.stop = _RecordingStop(len(session_seconds))
    run_inbox_idle_loop(ctx)
    return ctx.stop.waits


def test_a_connection_that_keeps_failing_is_retried_more_and_more_slowly(
    monkeypatch,
) -> None:
    assert _backoffs(monkeypatch, *[0.0] * 8) == [1, 2, 4, 8, 16, 32, 60, 60]


def test_a_session_that_held_starts_the_backoff_over(monkeypatch) -> None:
    """Without this, INBOX waited a minute after every drop from the seventh
    in the daemon's life on, however healthy it had been in between."""
    held = MAX_BACKOFF_SECONDS + 1
    assert _backoffs(monkeypatch, 0.0, 0.0, 0.0, held, 0.0) == [1, 2, 4, 1, 2]
