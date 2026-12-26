# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""A stop ends a long folder sync after the batch in flight (#479).

`sync_mailbox` used to run its whole pass whatever the stop event said, so a
stop during a large backlog outlasted the daemon's shutdown grace. Every test
sets the stop while a batch is being fetched and looks at what was committed.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from localmail import sync
from localmail.idle import _sync_inbox
from localmail.poller import _sync_folder
from localmail.sync import sync_mailbox, upsert_mailbox

from . import _eml
from ._fake_imap import FakeIMAPClient
from .test_daemon import make_ctx, pool  # noqa: F401 - `pool` is a fixture
from .test_sync import _ensure_account, make_account

BATCH = 2
MESSAGES = 7


def _distinct(i: int) -> bytes:
    return _eml.plain().replace(b"plain-123@", f"plain-{i}@".encode())


class _StopsDuringFetch(FakeIMAPClient):
    """Sets `stop` while it answers the `nth` FETCH (0: never)."""

    def __init__(self, stop: threading.Event, nth: int) -> None:
        super().__init__()
        self._stop = stop
        self._nth = nth
        self.fetches = 0
        self.add_folder("INBOX")
        for i in range(MESSAGES):
            self.append("INBOX", _distinct(i))

    def fetch(self, uids, data):
        self.fetches += 1
        if self.fetches == self._nth:
            self._stop.set()
        return super().fetch(uids, data)


@pytest.fixture(autouse=True)
def _small_batches(monkeypatch) -> None:
    monkeypatch.setattr(sync, "BATCH_SIZE", BATCH)


def _run(conn, imap, tmp_path: Path, stop: threading.Event) -> int:
    account_id = _ensure_account(conn, make_account())
    mailbox = upsert_mailbox(
        conn, account_id=account_id, name="INBOX", delimiter=None, flags=[]
    )
    conn.commit()
    return sync_mailbox(
        conn, imap, account_id=account_id, mailbox=mailbox,
        attachments_root=tmp_path, should_stop=stop.is_set,
    )


def _committed(conn) -> tuple[int, int | None]:
    """(messages, uidnext) as committed: uncommitted work is thrown away first."""
    conn.rollback()
    row = conn.execute(
        "SELECT (SELECT count(*) FROM messages), "
        "(SELECT uidnext FROM mailboxes WHERE name = 'INBOX')"
    ).fetchone()
    assert row is not None
    return row


def test_a_stop_ends_the_pass_after_the_batch_in_flight(db_conn, tmp_path) -> None:
    stop = threading.Event()
    imap = _StopsDuringFetch(stop, nth=2)

    assert _run(db_conn, imap, tmp_path, stop) == 2 * BATCH

    assert imap.fetches == 2
    assert _committed(db_conn) == (2 * BATCH, 2 * BATCH + 1)


def test_the_next_run_resumes_there_and_loses_nothing(db_conn, tmp_path) -> None:
    stop = threading.Event()
    imap = _StopsDuringFetch(stop, nth=2)
    _run(db_conn, imap, tmp_path, stop)
    stop.clear()

    assert _run(db_conn, imap, tmp_path, stop) == MESSAGES - 2 * BATCH

    assert _committed(db_conn) == (MESSAGES, MESSAGES + 1)


def test_a_stop_before_the_first_batch_leaves_the_checkpoint_alone(
    db_conn, tmp_path,
) -> None:
    """Above all it must not record the server's UIDNEXT, as an empty folder
    does: that would skip every message not yet fetched."""
    stop = threading.Event()
    stop.set()
    imap = _StopsDuringFetch(stop, nth=0)

    assert _run(db_conn, imap, tmp_path, stop) == 0

    assert imap.fetches == 0
    messages, uidnext = _committed(db_conn)
    assert messages == 0
    assert uidnext in (None, 1)


def test_a_held_uid_still_clamps_the_checkpoint_of_a_stopped_pass(
    db_conn, tmp_path,
) -> None:
    stop = threading.Event()
    imap = _StopsDuringFetch(stop, nth=2)
    imap.suppress_body.add(2)

    _run(db_conn, imap, tmp_path, stop)

    assert _committed(db_conn) == (2 * BATCH - 1, 2)


def test_a_pass_nobody_stops_syncs_everything(db_conn, tmp_path) -> None:
    imap = _StopsDuringFetch(threading.Event(), nth=0)
    assert _run(db_conn, imap, tmp_path, threading.Event()) == MESSAGES


def test_a_stopped_pass_says_so(db_conn, tmp_path, caplog) -> None:
    caplog.set_level("INFO", logger="localmail.sync")
    stop = threading.Event()
    _run(db_conn, _StopsDuringFetch(stop, nth=2), tmp_path, stop)
    assert any(
        "INBOX" in m and f"{2 * BATCH} of {MESSAGES}" in m for m in caplog.messages
    )


@pytest.mark.parametrize("worker", ["idle", "poll"])
def test_both_workers_hand_over_their_stop_event(
    worker, pool, tmp_path,  # noqa: F811
) -> None:
    stop = threading.Event()
    imap = _StopsDuringFetch(stop, nth=1)
    ctx = make_ctx(pool, tmp_path, stop)

    if worker == "idle":
        inserted = _sync_inbox(ctx, imap, ctx.account_id)
    else:
        inserted = _sync_folder(ctx, imap, ctx.account_id, "INBOX", None, [])

    assert inserted == BATCH
    assert imap.fetches == 1
