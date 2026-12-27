# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""A stop ends a long folder sync after the batch in flight (#479).

`sync_mailbox` used to run its whole pass whatever the stop event said, so a
stop during a large backlog outlasted the daemon's shutdown grace. Most tests
set the stop while a batch is being fetched and look at what was committed.
"""

from __future__ import annotations

import inspect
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

    assert imap.fetches == 4  # not the first two batches again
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


def _renumbered(db_conn, tmp_path: Path, stop: threading.Event, nth: int):
    """A folder synced up to UIDNEXT 8 and then rebuilt by the server with a new
    UIDVALIDITY: seven other messages, numbered from 1 again."""
    old = _StopsDuringFetch(threading.Event(), nth=0)
    _run(db_conn, old, tmp_path, threading.Event())
    new = _StopsDuringFetch(stop, nth=nth)
    new.bump_uidvalidity("INBOX")
    new.folders["INBOX"].messages.clear()
    for i in range(MESSAGES):
        new.append("INBOX", _distinct(100 + i))
    return new


def test_a_stop_during_a_renumbered_folder_s_resync_loses_nothing(
    db_conn, tmp_path,
) -> None:
    """The first checkpoint used to keep the old numbering's UIDNEXT, so the
    next run began past everything not yet fetched."""
    stop = threading.Event()
    imap = _renumbered(db_conn, tmp_path, stop, nth=1)
    _run(db_conn, imap, tmp_path, stop)
    assert _committed(db_conn) == (MESSAGES + BATCH, BATCH + 1)
    stop.clear()

    assert _run(db_conn, imap, tmp_path, stop) == MESSAGES - BATCH

    assert _committed(db_conn) == (2 * MESSAGES, MESSAGES + 1)


def test_mail_arriving_after_a_folder_was_renumbered_is_synced(
    db_conn, tmp_path,
) -> None:
    """The same slip without a stop: a folder rebuilt with fewer messages kept
    the old, higher UIDNEXT, and new mail below it was never looked for."""
    stop = threading.Event()
    imap = _renumbered(db_conn, tmp_path, stop, nth=0)
    for uid in range(4, MESSAGES + 1):
        del imap.folders["INBOX"].messages[uid]
    assert _run(db_conn, imap, tmp_path, stop) == 3
    assert _committed(db_conn) == (MESSAGES + 3, 4)

    imap.append("INBOX", _distinct(200))

    assert _run(db_conn, imap, tmp_path, stop) == 1


def test_an_emptied_and_renumbered_folder_forgets_the_old_checkpoint(
    db_conn, tmp_path,
) -> None:
    """On a server that reports no UIDNEXT there is only the stored one."""
    stop = threading.Event()
    imap = _renumbered(db_conn, tmp_path, stop, nth=0)
    imap.folders["INBOX"].messages.clear()
    imap.reported_uidnext = 0

    assert _run(db_conn, imap, tmp_path, stop) == 0

    assert _committed(db_conn) == (MESSAGES, 1)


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


def test_should_stop_cannot_be_forgotten() -> None:
    """A worker that left it out would be deaf to a stop, silently."""
    parameter = inspect.signature(sync_mailbox).parameters["should_stop"]
    assert parameter.default is inspect.Parameter.empty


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
