# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Two different messages under one Message-Id are reported, not dropped in
silence (#503).

The dedup itself is unchanged: the first one stored keeps the row.
"""

from __future__ import annotations

import hashlib
import logging
from email.message import EmailMessage
from pathlib import Path

import psycopg
import pytest

from localmail import sync as sync_mod
from localmail.importer import runner
from localmail.message_collision import SENDER, SUBJECT, collision_differences
from localmail.parser import ATTACHMENTS_ONLY_SUBJECT
from localmail.sync import process_one_message

from . import _eml
from ._fake_imap import FakeIMAPClient
from .test_importer_runner import _TW, _archive, _conn_factory, _job, _make_mbox, _read_job
from .test_sync import _ensure_account, _sync, make_account

COLLISION_LOGGER = "localmail.sync"
SHARED_ID = "<shared@example.com>"


def _mail(
    *, sender: str = "Alice <alice@example.com>", subject: str | None = "Hello",
    body: str = "body", message_id: str | None = SHARED_ID, received: str | None = None,
) -> bytes:
    msg = EmailMessage()
    if received is not None:
        msg["Received"] = received
    msg["From"] = sender
    if subject is not None:
        msg["Subject"] = subject
    if message_id is not None:
        msg["Message-Id"] = message_id
    msg.set_content(body)
    return msg.as_bytes()


# --- the pure rule -----------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "incoming", "expected"),
    [
        (("a@x", "Hi"), ("a@x", "Hi"), ()),
        (("a@x", "Hi"), ("b@x", "Hi"), (SENDER,)),
        # Both pairs found on a live archive share the sender: a newsletter
        # that reuses one Message-Id for every issue.
        (("a@x", "January"), ("a@x", "February"), (SUBJECT,)),
        (("a@x", "Hi"), ("b@x", "Delayed"), (SENDER, SUBJECT)),
        (("A@X", "HI"), (" a@x ", "hi"), ()),
        # Rows written by an older parser hold the same subject folded
        # differently.
        (("a@x", "one  two\t three "), ("a@x", "one two three"), ()),
        ((None, None), (None, None), ()),
        ((None, None), ("", " "), ()),
        ((None, "Hi"), ("a@x", "Hi"), (SENDER,)),
        (("a@x", None), ("a@x", "Hi"), (SUBJECT,)),
        # A list footer is a part of its own, so the parser gives the returned
        # copy of a mail without a subject its placeholder.
        (("a@x", None), ("a@x", ATTACHMENTS_ONLY_SUBJECT), ()),
        (("a@x", ATTACHMENTS_ONLY_SUBJECT), ("a@x", "Hi"), (SUBJECT,)),
    ],
)
def test_collision_differences(
    stored: tuple[str | None, str | None],
    incoming: tuple[str | None, str | None],
    expected: tuple[str, ...],
) -> None:
    assert collision_differences(
        stored_sender=stored[0], stored_subject=stored[1],
        sender=incoming[0], subject=incoming[1],
    ) == expected


# --- against the database ----------------------------------------------------


def _store(
    conn: psycopg.Connection, root: Path, raw: bytes, *, folder: str, uid: int,
) -> tuple[int, bool]:
    account_id = _ensure_account(conn, make_account())
    mailbox = sync_mod.upsert_mailbox(
        conn, account_id=account_id, name=folder, delimiter="/", flags=[],
    )
    return process_one_message(
        conn, account_id=account_id, mailbox_id=mailbox.id, uid=uid, raw=raw,
        flags=[], attachments_root=root,
    )


def _collisions(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if r.name == COLLISION_LOGGER and r.levelno == logging.WARNING
        and "share a Message-Id" in r.getMessage()
    ]


@pytest.mark.parametrize(
    ("second", "named"),
    [
        (_mail(sender="mailer-daemon@example.net"), "sender"),
        (_mail(subject="Another month"), "subject"),
        (_mail(sender="mailer-daemon@example.net", subject="Delayed"), "sender, subject"),
    ],
    ids=["sender", "subject", "both"],
)
def test_a_different_message_under_a_stored_id_is_reported(
    db_conn: psycopg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    second: bytes, named: str,
) -> None:
    first_id, _ = _store(db_conn, tmp_path, _mail(), folder="INBOX", uid=1)
    with caplog.at_level(logging.WARNING, logger=COLLISION_LOGGER):
        second_id, inserted = _store(db_conn, tmp_path, second, folder="Sent", uid=42)

    # What is stored does not change: the first one keeps the row, and the
    # second one's folder is shown on it.
    assert (second_id, inserted) == (first_id, False)
    rows = db_conn.execute("SELECT id, raw_sha256 FROM messages").fetchall()
    assert rows == [(first_id, hashlib.sha256(_mail()).digest())]
    labels = db_conn.execute(
        "SELECT mb.name, ml.uid FROM message_labels ml"
        " JOIN mailboxes mb ON mb.id = ml.mailbox_id"
        " WHERE ml.message_id = %s ORDER BY mb.name", (first_id,),
    ).fetchall()
    assert labels == [("INBOX", 1), ("Sent", 42)]
    (line,) = _collisions(caplog)
    assert f"differ in {named};" in line
    assert f"message {first_id}" in line
    assert "UID 42 in 'Sent'" in line
    assert SHARED_ID in line


def test_the_report_quotes_no_sender_and_no_subject(
    db_conn: psycopg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    _store(db_conn, tmp_path, _mail(subject="Private one"), folder="INBOX", uid=1)
    with caplog.at_level(logging.WARNING, logger=COLLISION_LOGGER):
        _store(db_conn, tmp_path,
               _mail(sender="bob@example.net", subject="Private two"),
               folder="INBOX", uid=2)
    (line,) = _collisions(caplog)
    for private in ("alice", "bob@", "Private"):
        assert private not in line


def test_a_control_character_in_the_id_cannot_forge_a_log_line(
    db_conn: psycopg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    raw = b"Message-Id: <a\x1bb@x>\r\nFrom: %s\r\nSubject: s\r\n\r\nbody\r\n"
    _store(db_conn, tmp_path, raw % b"a@x", folder="INBOX", uid=1)
    with caplog.at_level(logging.WARNING, logger=COLLISION_LOGGER):
        _store(db_conn, tmp_path, raw % b"b@x", folder="INBOX", uid=2)
    (line,) = _collisions(caplog)
    assert line.isprintable()


@pytest.mark.parametrize(
    "again",
    [
        _mail(),
        # The usual case: one message, other transport headers and a footer.
        _mail(received="from relay by mx; Wed, 01 Jan 2025 12:00:00 +0000",
              body="body\n-- \nlist footer"),
    ],
    ids=["same bytes", "same mail, other bytes"],
)
def test_another_copy_of_the_same_message_is_not_reported(
    db_conn: psycopg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    again: bytes,
) -> None:
    first_id, _ = _store(db_conn, tmp_path, _mail(), folder="INBOX", uid=1)
    with caplog.at_level(logging.WARNING, logger=COLLISION_LOGGER):
        assert _store(db_conn, tmp_path, again, folder="Work", uid=7) == (first_id, False)
    assert _collisions(caplog) == []


def test_the_same_bytes_are_never_a_collision_however_the_row_was_parsed(
    db_conn: psycopg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """An older parser may have stored other values for the very same mail."""
    first_id, _ = _store(db_conn, tmp_path, _mail(), folder="INBOX", uid=1)
    db_conn.execute(
        "UPDATE messages SET subject = 'older parse', from_addr = NULL WHERE id = %s",
        (first_id,),
    )
    with caplog.at_level(logging.WARNING, logger=COLLISION_LOGGER):
        _store(db_conn, tmp_path, _mail(), folder="Work", uid=7)
    assert _collisions(caplog) == []


def test_messages_without_an_id_are_never_a_collision(
    db_conn: psycopg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    raw = _eml.no_message_id()
    with caplog.at_level(logging.WARNING, logger=COLLISION_LOGGER):
        _store(db_conn, tmp_path, raw, folder="INBOX", uid=1)
        _store(db_conn, tmp_path, raw, folder="Work", uid=1)
        _store(db_conn, tmp_path, _mail(message_id=None), folder="INBOX", uid=2)
    assert _collisions(caplog) == []


def test_a_sync_reports_it_and_carries_on(
    db_conn: psycopg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    imap = FakeIMAPClient()
    imap.add_folder("INBOX")
    for raw in (_mail(), _mail(subject="Another month"), _eml.plain()):
        imap.append("INBOX", raw)
    with caplog.at_level(logging.WARNING, logger=COLLISION_LOGGER):
        assert _sync(db_conn, imap, attachments_root=tmp_path) == {"INBOX": 2}
    assert len(_collisions(caplog)) == 1
    row = db_conn.execute("SELECT count(*) FROM failed_messages").fetchone()
    assert row is not None
    assert row[0] == 0


def test_an_import_reports_it_and_counts_a_duplicate(
    db_conn: psycopg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    path = _make_mbox(tmp_path, _mail(), _mail(subject="Another month"))
    job_id = _job(db_conn, _archive(db_conn), path)
    with caplog.at_level(logging.WARNING, logger=COLLISION_LOGGER):
        runner.run_import(
            _conn_factory, job_id, attachments_root=tmp_path / "b",
            checkpoint_every=50, checkpoint_seconds=3600, **_TW,
        )
    assert len(_collisions(caplog)) == 1
    job = _read_job(db_conn, job_id)
    assert (job["status"], job["inserted"], job["skipped_dup"], job["failed"]) == (
        "completed", 1, 1, 0,
    )
