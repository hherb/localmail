# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""``localmail recover-dropped-messages`` (#503), against a database.

``_drop`` puts the archive into the state the old dedup left: the second mail
has no row, and its UID is on the first one's label.
"""

from __future__ import annotations

from pathlib import Path

import psycopg
import pytest
from click.testing import CliRunner

from localmail import dropped_recovery
from localmail.cli import main
from localmail.dropped_recovery import RecoveryResult, recover_dropped_messages
from localmail.sync import retry_failed_messages

from . import _eml
from ._fake_imap import FakeIMAPClient
from ._same_id import LATER, mail
from .test_internal_date_utc import _fake_open, _make_db_account, _write_config
from .test_sync import _ensure_account, _sync, make_account

FIRST = mail(subject="first")
SECOND = mail(subject="second", date=LATER)


def _server(**folders: list[bytes]) -> FakeIMAPClient:
    imap = FakeIMAPClient()
    for name, mails in folders.items():
        imap.add_folder(name)
        for raw in mails:
            imap.append(name, raw)
    return imap


def _drop(conn: psycopg.Connection, subject: str, *, into: str) -> None:
    ids = dict(conn.execute("SELECT subject, id FROM messages").fetchall())
    gone, kept = ids[subject], ids[into]
    labels = conn.execute(
        "DELETE FROM message_labels WHERE message_id = %s RETURNING mailbox_id, uid",
        (gone,)).fetchall()
    conn.execute("DELETE FROM messages WHERE id = %s", (gone,))
    for mailbox_id, uid in labels:
        conn.execute(
            "INSERT INTO message_labels (message_id, mailbox_id, uid) VALUES (%s, %s, %s)"
            " ON CONFLICT (message_id, mailbox_id) DO UPDATE SET uid = EXCLUDED.uid",
            (kept, mailbox_id, uid))
    conn.commit()


def _recover(conn: psycopg.Connection, imap: FakeIMAPClient, root: Path,
             *, dry_run: bool = False) -> RecoveryResult:
    return recover_dropped_messages(
        conn, imap, account_id=_ensure_account(conn, make_account()),
        attachments_root=root, dry_run=dry_run)


def _state(conn: psycopg.Connection) -> list[tuple[str, int, str]]:
    return conn.execute(
        "SELECT mb.name, l.uid, m.subject FROM message_labels l"
        " JOIN messages m ON m.id = l.message_id"
        " JOIN mailboxes mb ON mb.id = l.mailbox_id ORDER BY 1, 2").fetchall()


@pytest.mark.parametrize(
    "folders",
    [
        {"INBOX": [FIRST, _eml.plain(), SECOND]},      # both in one folder
        {"INBOX": [FIRST], "Sent": [SECOND]},            # the reported case
        {"INBOX": [FIRST, SECOND], "All": [_eml.plain(), FIRST, SECOND], "Work": [SECOND]},
    ],
    ids=["one folder", "two folders", "several"],
)
def test_a_dropped_mail_comes_back_and_every_label_is_right(
    db_conn: psycopg.Connection, tmp_path: Path, folders: dict[str, list[bytes]],
) -> None:
    imap = _server(**folders)
    _sync(db_conn, imap, attachments_root=tmp_path)
    as_it_should_be = _state(db_conn)
    _drop(db_conn, "second", into="first")
    dropped = _state(db_conn)
    assert dropped != as_it_should_be

    rehearsal = _recover(db_conn, imap, tmp_path, dry_run=True)
    assert rehearsal.recovered == 1
    assert _state(db_conn) == dropped

    result = _recover(db_conn, imap, tmp_path)
    assert (result.recovered, result.failed, result.no_body) == (1, 0, 0)
    assert _state(db_conn) == as_it_should_be
    again = _recover(db_conn, imap, tmp_path)
    assert (again.recovered, again.relinked) == (0, 0)


def test_mails_of_one_size_are_told_apart_by_their_date(
    db_conn: psycopg.Connection, tmp_path: Path,
) -> None:
    other = mail(subject="other", date=LATER)
    assert len(other) == len(FIRST)
    imap = _server(INBOX=[FIRST], Sent=[other])
    _sync(db_conn, imap, attachments_root=tmp_path)
    _drop(db_conn, "other", into="first")
    assert _recover(db_conn, imap, tmp_path).recovered == 1


def test_mails_of_one_date_are_told_apart_by_their_size(
    db_conn: psycopg.Connection, tmp_path: Path,
) -> None:
    imap = _server(INBOX=[FIRST], Sent=[mail(subject="longer one")])
    _sync(db_conn, imap, attachments_root=tmp_path)
    _drop(db_conn, "longer one", into="first")
    assert _recover(db_conn, imap, tmp_path).recovered == 1


def test_mails_of_one_size_and_date_in_one_folder_are_found_by_the_missing_label(
    db_conn: psycopg.Connection, tmp_path: Path,
) -> None:
    other = mail(subject="other")
    assert len(other) == len(FIRST)
    imap = _server(INBOX=[FIRST, other])
    _sync(db_conn, imap, attachments_root=tmp_path)
    as_it_should_be = _state(db_conn)
    _drop(db_conn, "other", into="first")
    assert _recover(db_conn, imap, tmp_path).recovered == 1
    assert _state(db_conn) == as_it_should_be


def test_a_wrong_size_and_a_true_second_copy_change_nothing(
    db_conn: psycopg.Connection, tmp_path: Path,
) -> None:
    imap = _server(INBOX=[FIRST, _eml.plain(), b"Received: from relay\n" + FIRST])
    _sync(db_conn, imap, attachments_root=tmp_path)
    before = _state(db_conn)
    imap.size_error = {2: -2}
    assert _recover(db_conn, imap, tmp_path) == RecoveryResult(checked=3)
    assert _state(db_conn) == before


def test_only_suspects_are_fetched_with_their_body(
    db_conn: psycopg.Connection, tmp_path: Path,
) -> None:
    imap = _server(INBOX=[_eml.plain(), FIRST, SECOND, _eml.with_attachment()])
    _sync(db_conn, imap, attachments_root=tmp_path)
    _drop(db_conn, "second", into="first")
    imap.fetched_bodies.clear()
    _recover(db_conn, imap, tmp_path)
    assert sorted(imap.fetched_bodies) == [2, 3]


def test_mail_past_the_checkpoint_and_failed_mail_are_left_to_their_owners(
    db_conn: psycopg.Connection, tmp_path: Path,
) -> None:
    imap = _server(INBOX=[_eml.plain(), _eml.multipart_alt()])
    _sync(db_conn, imap, attachments_root=tmp_path)
    db_conn.execute(
        "INSERT INTO failed_messages (account_id, mailbox_id, uid, raw_bytes, raw_sha256,"
        " error_class, error_message, error_traceback)"
        " SELECT account_id, id, 2, '', '', 'X', 'x', 'x' FROM mailboxes")
    db_conn.execute("DELETE FROM message_labels WHERE uid = 2")
    db_conn.commit()
    imap.append("INBOX", SECOND)
    assert _recover(db_conn, imap, tmp_path) == RecoveryResult(checked=1)


def test_a_mail_that_cannot_be_stored_can_be_retried(
    db_conn: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    imap = _server(INBOX=[FIRST, SECOND])
    _sync(db_conn, imap, attachments_root=tmp_path)
    as_it_should_be = _state(db_conn)
    _drop(db_conn, "second", into="first")

    def broken(*args: object, **kw: object) -> None:
        raise ValueError("no")

    monkeypatch.setattr(dropped_recovery, "process_one_message", broken)
    result = _recover(db_conn, imap, tmp_path)
    assert (result.recovered, result.failed) == (0, 1)
    assert retry_failed_messages(db_conn, attachments_root=tmp_path) == (1, 0)
    assert _state(db_conn) == as_it_should_be


def test_contention_stops_the_command_and_records_no_failure(
    db_conn: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    imap = _server(INBOX=[FIRST, SECOND])
    _sync(db_conn, imap, attachments_root=tmp_path)
    _drop(db_conn, "second", into="first")
    before = _state(db_conn)

    def contended(*args: object, **kw: object) -> None:
        raise psycopg.errors.DeadlockDetected("x")

    monkeypatch.setattr(dropped_recovery, "process_one_message", contended)
    with pytest.raises(psycopg.errors.DeadlockDetected):
        _recover(db_conn, imap, tmp_path)
    assert _state(db_conn) == before
    assert db_conn.execute("SELECT count(*) FROM failed_messages").fetchone() == (0,)


def test_a_suspect_without_a_body_is_reported(
    db_conn: psycopg.Connection, tmp_path: Path,
) -> None:
    imap = _server(INBOX=[FIRST, SECOND])
    _sync(db_conn, imap, attachments_root=tmp_path)
    _drop(db_conn, "second", into="first")
    before = _state(db_conn)
    imap.suppress_body = {1, 2}
    result = _recover(db_conn, imap, tmp_path)
    assert (result.recovered, result.no_body) == (0, 2)
    assert _state(db_conn) == before


def test_the_command(
    db_conn: psycopg.Connection, db_dsn: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, memory_keyring: object,
) -> None:
    from localmail import cli as cli_mod

    _make_db_account(db_dsn, "work")
    config = _write_config(tmp_path, db_dsn)
    imap = _server(INBOX=[FIRST, SECOND])
    monkeypatch.setattr(cli_mod, "open_connection", _fake_open(imap))

    def run(*args: str) -> tuple[int, str]:
        r = CliRunner().invoke(main, ["--config", str(config), *args, "--no-ssl"])
        return r.exit_code, r.output

    assert run("sync")[0] == 0
    _drop(db_conn, "second", into="first")
    code, output = run("recover-dropped-messages", "--dry-run")
    assert (code, "1 dropped message(s) would be stored" in output) == (0, True)
    code, output = run("recover-dropped-messages", "--account", "work")
    assert (code, "1 dropped message(s) stored" in output) == (0, True)
    code, output = run("recover-dropped-messages")
    assert (code, "0 dropped message(s) stored" in output) == (0, True)

    imap.bump_uidvalidity("INBOX")
    code, output = run("recover-dropped-messages")
    assert (code, "skipped mailbox(es) INBOX" in output) == (1, True)
