# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Two different messages under one Message-Id are both kept (#503)."""

from __future__ import annotations

import logging
from pathlib import Path

import psycopg
import pytest

from localmail import sync as sync_mod
from localmail.importer import runner
from localmail.message_identity import content_differences, message_content
from localmail.parser import parse_message
from localmail.sync import process_one_message

from . import _eml
from ._fake_imap import FakeIMAPClient
from ._same_id import LATER, SHARED_ID, attached_mail, mail
from .test_importer_runner import _TW, _archive, _conn_factory, _job, _make_mbox, _read_job
from .test_sync import _ensure_account, _sync, make_account

# --- the pure rule -----------------------------------------------------------


@pytest.mark.parametrize(
    ("other", "expected"),
    [
        (mail(sender="mailer-daemon@example.net"), ("sender",)),
        (mail(to="carol@example.com"), ("to",)),
        (mail(cc="carol@example.com"), ("cc",)),
        (mail(bcc="carol@example.com"), ("bcc",)),
        (mail(subject="Another month"), ("subject",)),
        (mail(subject=None), ("subject",)),
        # Found on a live archive: a notice that repeats word for word.
        (mail(date=LATER), ("date",)),
        (mail(date=None), ("date",)),
        (mail(body="Body"), ("body",)),
        (mail(date=LATER, body="other"), ("date", "body")),
    ],
)
def test_what_a_reader_sees_makes_a_different_message(
    other: bytes, expected: tuple[str, ...],
) -> None:
    a, b = message_content(mail()), message_content(other)
    assert content_differences(a, b) == expected
    assert content_differences(b, a) == expected


@pytest.mark.parametrize(
    "copy",
    [
        mail(),
        mail(received="from relay by mx; Wed, 01 Jan 2025 12:00:00 +0000"),
        mail(sender="ALICE@example.com"),
        mail(body="one\ntwo\n").replace(b"\n", b"\r\n"),
        mail() + b"\n\n",
        mail().replace(b"Subject: Hello", b"Subject:\n  Hello"),
        mail().replace(b"Date:", b"DATE:"),
    ],
    ids=["same", "trace header", "address case", "line endings", "blank tail",
         "folding", "header spelling"],
)
def test_what_transport_changes_does_not(copy: bytes) -> None:
    original = mail(body="one\ntwo\n") if b"two" in copy else mail()
    assert content_differences(message_content(original), message_content(copy)) == ()


def test_two_dates_no_parser_reads_still_differ() -> None:
    one, two = (mail().replace(b"Wed, 01 Jan 2025 12:00:00 +0000", d)
                for d in (b"yesterday", b"today"))
    assert parse_message(one).date_sent is parse_message(two).date_sent is None
    assert content_differences(message_content(one), message_content(two)) == ("date",)


def test_mails_that_differ_only_in_an_attached_mail_differ() -> None:
    """The parser stores both attached mails as empty parts (#485)."""
    one, two = (mail(attached=attached_mail(t)) for t in ("first", "second"))
    assert content_differences(message_content(one), message_content(two)) == ("body",)


# --- against the database ----------------------------------------------------


def _store(
    conn: psycopg.Connection, root: Path, raw: bytes, *, folder: str = "INBOX", uid: int,
) -> tuple[int, bool]:
    account_id = _ensure_account(conn, make_account())
    mailbox = sync_mod.upsert_mailbox(
        conn, account_id=account_id, name=folder, delimiter="/", flags=[],
    )
    return process_one_message(
        conn, account_id=account_id, mailbox_id=mailbox.id, uid=uid, raw=raw,
        flags=[], attachments_root=root,
    )


def _subjects_by_uid(conn: psycopg.Connection) -> list[tuple[int, str]]:
    return conn.execute(
        "SELECT l.uid, m.subject FROM message_labels l"
        " JOIN messages m ON m.id = l.message_id ORDER BY l.uid").fetchall()


def test_a_different_message_under_a_stored_id_gets_its_own_row(
    db_conn: psycopg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    first_id, _ = _store(db_conn, tmp_path, mail(subject="Private one"), uid=1)
    with caplog.at_level(logging.INFO, logger="localmail.sync"):
        second_id, inserted = _store(db_conn, tmp_path, mail(subject="Private two"), uid=2)

    assert inserted
    assert second_id != first_id
    assert _subjects_by_uid(db_conn) == [(1, "Private one"), (2, "Private two")]
    (line,) = [r.getMessage() for r in caplog.records]
    assert f"{SHARED_ID!r} of stored message {first_id}" in line
    assert "differ in subject" in line
    assert "Private" not in line  # no private content in the journal


def test_each_of_them_is_found_again(db_conn: psycopg.Connection, tmp_path: Path) -> None:
    mails = [mail(), mail(date=LATER), mail(body="third")]
    ids = [_store(db_conn, tmp_path, raw, uid=n)[0] for n, raw in enumerate(mails, 1)]
    assert len(set(ids)) == len(mails)
    # The same bytes, and then the same mail in other bytes.
    for n, raw in enumerate(mails, 1):
        relayed = b"Received: from relay\n" + raw
        assert _store(db_conn, tmp_path, raw, folder="Work", uid=n) == (ids[n - 1], False)
        assert _store(db_conn, tmp_path, relayed, folder="List", uid=n) == (ids[n - 1], False)


def test_a_copy_is_compared_with_the_stored_bytes_not_the_stored_columns(
    db_conn: psycopg.Connection, tmp_path: Path,
) -> None:
    """A row an older parser wrote can hold other text for the same mail."""
    first_id, _ = _store(db_conn, tmp_path, mail(), uid=1)
    db_conn.execute("UPDATE messages SET subject = 'old reading', date_sent = NULL")
    assert _store(db_conn, tmp_path, b"Received: from relay\n" + mail(),
                  folder="Work", uid=1) == (first_id, False)


def test_only_so_many_stored_mails_are_read_for_one_arrival(
    db_conn: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the limit an old mail's copy is stored again, never lost."""
    monkeypatch.setattr(sync_mod, "MAX_SAME_ID_COMPARED", 2)
    for n in range(1, 4):
        _store(db_conn, tmp_path, mail(body=str(n)), uid=n)
    read: list[bytes] = []
    real = sync_mod.message_content
    monkeypatch.setattr(
        sync_mod, "message_content", lambda raw: (read.append(raw), real(raw))[1])
    _, inserted = _store(db_conn, tmp_path, b"Received: from relay\n" + mail(body="1"), uid=4)
    assert inserted
    assert len(read) == 1 + 2  # the arrival, and two stored ones


def test_the_same_bytes_cannot_be_stored_twice(db_conn: psycopg.Connection, tmp_path: Path) -> None:
    """The index is what stops two threads that both missed the row."""
    _store(db_conn, tmp_path, mail(), uid=1)
    with pytest.raises(psycopg.errors.UniqueViolation):
        db_conn.execute(
            "INSERT INTO messages (account_id, message_id, raw_sha256, headers, raw_bytes,"
            " size_bytes) SELECT account_id, message_id, raw_sha256, headers, raw_bytes,"
            " size_bytes FROM messages")


def test_an_import_keeps_both(db_conn: psycopg.Connection, tmp_path: Path) -> None:
    path = _make_mbox(tmp_path, mail(), mail(date=LATER), mail())
    job_id = _job(db_conn, _archive(db_conn), path)
    runner.run_import(
        _conn_factory, job_id, attachments_root=tmp_path / "b",
        checkpoint_every=50, checkpoint_seconds=3600, **_TW,
    )
    job = _read_job(db_conn, job_id)
    assert (job["status"], job["inserted"], job["skipped_dup"], job["failed"]) == (
        "completed", 2, 1, 0)


def test_a_retry_stores_a_failed_mail_whose_id_another_mail_has(
    db_conn: psycopg.Connection, tmp_path: Path,
) -> None:
    """It used to count as recovered, and the only copy was deleted."""
    _store(db_conn, tmp_path, mail(), uid=1)
    row = db_conn.execute("SELECT account_id, id FROM mailboxes").fetchone()
    assert row is not None
    sync_mod.record_failed_message(
        db_conn, account_id=row[0], mailbox_id=row[1], uid=2,
        raw=mail(subject="Second"), exc=ValueError("x"))
    db_conn.commit()
    assert sync_mod.retry_failed_messages(db_conn, attachments_root=tmp_path) == (1, 0)
    assert _subjects_by_uid(db_conn) == [(1, "Hello"), (2, "Second")]


def test_mail_without_an_id_is_matched_by_its_bytes(
    db_conn: psycopg.Connection, tmp_path: Path,
) -> None:
    first_id, _ = _store(db_conn, tmp_path, _eml.no_message_id(), uid=1)
    assert _store(db_conn, tmp_path, _eml.no_message_id(), folder="Work", uid=1) == (first_id, False)
    assert _store(db_conn, tmp_path, mail(message_id=None), uid=2)[1]


def test_a_sync_keeps_both(db_conn: psycopg.Connection, tmp_path: Path) -> None:
    imap = FakeIMAPClient()
    imap.add_folder("INBOX")
    for raw in (mail(), mail(date=LATER), _eml.plain()):
        imap.append("INBOX", raw)
    assert _sync(db_conn, imap, attachments_root=tmp_path) == {"INBOX": 3}
    assert _sync(db_conn, imap, attachments_root=tmp_path) == {"INBOX": 0}
