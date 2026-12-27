# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Open authenticated IMAP connections (password or Gmail XOAUTH2)."""

from __future__ import annotations

import socket
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from imapclient import IMAPClient

from . import secrets
from .config import AccountConfig
from .oauth_gmail import fresh_access_token

# Fallback socket timeout for every blocking IMAP call (connect/login/select/
# search/fetch/list) when a caller passes no explicit bound. Without any bound
# imapclient blocks forever on a network black-hole (dropped packets, no RST).
# The daemon and CLI paths pass `[daemon] imap_timeout_s` instead — see the
# rationale on `DaemonConfig.imap_timeout_s`, which is the operator-tunable
# knob; this constant only keeps the bound non-infinite by default.
DEFAULT_IMAP_TIMEOUT_SECONDS = 60.0

# TCP keepalive on every IMAP socket (#416). Something on the path drops a
# silent TCP flow without telling either end. Measured with a silent IDLE to
# Gmail: from the Mac 420 s survived and 540 s was reset; from the DGX 420 s
# was already reset; from both, 540 s with keepalive survived. Silence is
# IDLE's normal state, so without this every renewal DONE got a reset.
TCP_KEEPALIVE_IDLE_S = 60
TCP_KEEPALIVE_INTERVAL_S = 30


def enable_tcp_keepalive(sock: socket.socket) -> None:
    """Probe an idle connection every `TCP_KEEPALIVE_IDLE_S` so the path keeps it."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    # Linux spells the idle option TCP_KEEPIDLE, macOS TCP_KEEPALIVE. Both by
    # `getattr`: typeshed declares each name only for its own platform, so a
    # plain attribute fails mypy on the other one.
    idle_option = (getattr(socket, "TCP_KEEPIDLE", None)
                   or getattr(socket, "TCP_KEEPALIVE"))
    sock.setsockopt(socket.IPPROTO_TCP, idle_option, TCP_KEEPALIVE_IDLE_S)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, TCP_KEEPALIVE_INTERVAL_S)


@contextmanager
def open_connection(
    account: AccountConfig,
    *,
    ssl: bool = True,
    gmail_client_secrets: Path | None = None,
    timeout: float = DEFAULT_IMAP_TIMEOUT_SECONDS,
) -> Iterator[IMAPClient]:
    client = IMAPClient(
        host=account.imap_host, port=account.imap_port, ssl=ssl, timeout=timeout
    )
    # Aware datetimes, not naive host-local ones: a naive INTERNALDATE is
    # stored in the Postgres session's zone, not the host's (#415).
    client.normalise_times = False
    try:
        # imapclient documents socket() as for polling only; that warns off
        # reads and writes, and setsockopt touches neither.
        enable_tcp_keepalive(client.socket())
        if account.auth_method == "password":
            password = secrets.get_password(account.name)
            if password is None:
                raise RuntimeError(
                    f"no password stored for {account.name!r}; "
                    f"run `localmail add-account {account.name}`"
                )
            client.login(account.email, password)

        elif account.auth_method == "oauth2":
            if account.oauth_provider != "gmail":
                raise NotImplementedError(
                    f"OAuth2 provider {account.oauth_provider!r} is not supported "
                    f"(only 'gmail' for now)"
                )
            if gmail_client_secrets is None:
                raise RuntimeError(
                    "account uses OAuth2 but no [gmail_oauth] client_secrets_file "
                    "was provided"
                )
            refresh_token = secrets.get_refresh_token(account.name)
            if refresh_token is None:
                raise RuntimeError(
                    f"no OAuth refresh token stored for {account.name!r}; "
                    f"run `localmail oauth-login {account.name}`"
                )
            access_token = fresh_access_token(refresh_token, gmail_client_secrets)
            client.oauth2_login(account.email, access_token)

        else:
            raise ValueError(f"unknown auth_method: {account.auth_method!r}")

        yield client
    finally:
        try:
            client.logout()
        except Exception:
            pass
