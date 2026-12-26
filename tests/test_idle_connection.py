# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""One IDLE step over a real `IMAPClient` and a real socket.

`FakeIMAPClient` cannot show either defect pinned here, because both are in how
imapclient waits: `idle_check` blocks for its whole timeout whatever the stop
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
from localmail.idle import HEARTBEAT_SECONDS, _idle_step

CLIENT_TIMEOUT_S = 5.0
STOP_AFTER_S = 0.2
# Far above one stop check, far below the full wait the old code made.
PROMPT_S = HEARTBEAT_SECONDS / 3
FAR_RENEWAL_S = 600.0


class _Server:
    """Just enough IMAP to log in and IDLE."""

    def __init__(self, *, drop_after_idle: bool = False, late: bytes = b"") -> None:
        self._drop = drop_after_idle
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
                    if self._drop:
                        conn.shutdown(socket.SHUT_RDWR)
                        return
                    stream.readline()  # DONE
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
        idle_renew_seconds=FAR_RENEWAL_S,
    )


def test_a_stop_during_idle_ends_the_step_promptly(connect) -> None:
    _server, client = connect()
    ctx = _ctx()
    timer = threading.Timer(STOP_AFTER_S, ctx.stop.set)
    timer.start()
    started = time.monotonic()

    _idle_step(ctx, client, 1, started + FAR_RENEWAL_S)

    assert ctx.stop.is_set()
    assert time.monotonic() - started < PROMPT_S


def test_a_connection_the_server_closed_raises_instead_of_spinning(connect) -> None:
    """Without a BYE, the old step returned at once, for ever: no error, no
    reconnect until the renewal, and a heartbeat write each time round."""
    _server, client = connect(drop_after_idle=True)

    with pytest.raises((client.AbortError, OSError)):
        _idle_step(_ctx(), client, 1, time.monotonic() + FAR_RENEWAL_S)


def test_mail_announced_with_the_reply_to_done_is_synced(connect, monkeypatch) -> None:
    """A renewal ends the IDLE, and the server may announce mail as it does."""
    synced: list[int] = []
    monkeypatch.setattr(idle_mod, "_sync_inbox", lambda ctx, imap, aid: synced.append(aid))
    server, client = connect(late=b"* 1 EXISTS")

    _idle_step(_ctx(), client, 7, time.monotonic())  # renewal due

    assert synced == [7]
    assert server.idles == 2
