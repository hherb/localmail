# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""``localmail repair-message-ids`` (#504), against a database.

``_pad`` puts a stored row into the state an older parser left: white space
around the ids. ``_store`` is the writer of today, so storing a padded mail
again makes the duplicate the issue describes.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from click.testing import CliRunner

from localmail import message_id_repair, sync
from localmail.cli import main
from localmail.message_id_repair import IdRepair, repair_message_ids

from ._same_id import LATER, SHARED_ID, mail

PADDED = f" {SHARED_ID}"
OTHER_ID = "<other@example.com>"
MAIL = mail()
OTHER = mail(message_id=OTHER_ID)
BLOCKED_TIMEOUT_S = 10.0
OLDER_DATE = datetime(2025, 1, 1, tzinfo=UTC)
NEWER_DATE = datetime(2025, 2, 1, tzinfo=UTC)


@pytest.fixture
def account(db_conn: psycopg.Connection) -> int:
    return _add_account(db_conn, "a")


def _add_account(conn: psycopg.Connection, name: str) -> int:
    row = conn.execute(
        "INSERT INTO accounts (name, email_address, imap_host, auth_method)"
        " VALUES (%s, 'a@x', 'h', 'password') RETURNING id", (name,)).fetchone()
    assert row is not None
    return row[0]


def _mailbox(conn: psycopg.Connection, account_id: int, name: str) -> int:
    conn.execute("INSERT INTO mailboxes (account_id, name) VALUES (%s, %s)"
                 " ON CONFLICT DO NOTHING", (account_id, name))
    row = conn.execute("SELECT id FROM mailboxes WHERE account_id = %s AND name = %s",
                       (account_id, name)).fetchone()
    assert row is not None
    return row[0]


def _store(
    conn: psycopg.Connection, root: Path, account_id: int, raw: bytes = MAIL, *,
    folder: str = "INBOX", uid: int = 1, flags: list[str] | None = None,
) -> int:
    message_id, _ = sync.process_one_message(
        conn, account_id=account_id, mailbox_id=_mailbox(conn, account_id, folder),
        uid=uid, raw=raw, flags=flags or [], attachments_root=root)
    conn.commit()
    return message_id


def _pad(conn: psycopg.Connection, row_id: int, stored: str = PADDED) -> None:
    conn.execute("UPDATE messages SET message_id = %s WHERE id = %s", (stored, row_id))
    conn.commit()


def _ids(conn: psycopg.Connection) -> dict[int, str | None]:
    return dict(conn.execute("SELECT id, message_id FROM messages").fetchall())


def _labels(conn: psycopg.Connection) -> list[tuple[int, str, int, list[str]]]:
    return conn.execute(
        "SELECT l.message_id, mb.name, l.uid, l.flags FROM message_labels l"
        " JOIN mailboxes mb ON mb.id = l.mailbox_id ORDER BY 1, 2").fetchall()


@pytest.fixture
def pair(db_conn, account, tmp_path) -> tuple[int, int]:
    """The reported case: a padded row, and the same mail filed under a new
    label later. (older, newer)."""
    older = _store(db_conn, tmp_path, account, folder="INBOX")
    _store(db_conn, tmp_path, account, folder="All", uid=7)
    _pad(db_conn, older)
    newer = _store(db_conn, tmp_path, account, folder="Work", uid=3, flags=["\\Seen"])
    assert newer != older
    return older, newer


@pytest.mark.parametrize(
    ("stored", "repaired"),
    [(PADDED, SHARED_ID), (f"\t{SHARED_ID}\r\n", SHARED_ID), (" ", None), (" <> ", None)],
)
def test_a_padded_id_becomes_what_the_parser_makes_of_it(
    db_conn, account, tmp_path, stored, repaired,
) -> None:
    row = _store(db_conn, tmp_path, account)
    _pad(db_conn, row, stored)

    result = repair_message_ids(db_conn, dry_run=False)

    assert result == IdRepair(scanned=1, renamed=1, replies=0, merged=())
    assert _ids(db_conn) == {row: repaired}


def test_the_mail_seen_again_after_the_repair_adds_no_row(
    db_conn, account, tmp_path,
) -> None:
    row = _store(db_conn, tmp_path, account)
    _pad(db_conn, row)
    repair_message_ids(db_conn, dry_run=False)

    assert _store(db_conn, tmp_path, account, folder="Work") == row


def test_a_pair_becomes_the_older_row_with_every_label(db_conn, pair) -> None:
    older, newer = pair

    result = repair_message_ids(db_conn, dry_run=False)

    assert result == IdRepair(scanned=1, renamed=0, replies=0, merged=((newer, older),))
    assert _ids(db_conn) == {older: SHARED_ID}
    assert _labels(db_conn) == [
        (older, "All", 7, []), (older, "INBOX", 1, []), (older, "Work", 3, ["\\Seen"])]


@pytest.mark.parametrize(
    ("older_date", "newer_date", "kept"),
    [(None, NEWER_DATE, NEWER_DATE), (OLDER_DATE, NEWER_DATE, OLDER_DATE)])
def test_the_only_known_arrival_date_is_not_lost(
    db_conn, pair, older_date, newer_date, kept,
) -> None:
    """`retry-failed` stores none, and no command refills an archive account's."""
    for row, date in zip(pair, (older_date, newer_date), strict=True):
        db_conn.execute("UPDATE messages SET internal_date = %s WHERE id = %s", (date, row))
    db_conn.commit()

    repair_message_ids(db_conn, dry_run=False)

    assert db_conn.execute("SELECT internal_date FROM messages").fetchall() == [(kept,)]


def test_the_older_row_stays_when_it_is_the_clean_one(
    db_conn, account, tmp_path,
) -> None:
    older = _store(db_conn, tmp_path, account)
    _pad(db_conn, older)
    newer = _store(db_conn, tmp_path, account, folder="Work")
    _pad(db_conn, older, "parked")
    _pad(db_conn, newer)
    _pad(db_conn, older, SHARED_ID)
    db_conn.execute("UPDATE messages SET in_reply_to = ' <root@x>'")
    db_conn.commit()

    # One In-Reply-To: the removed row's is not a repair.
    assert repair_message_ids(db_conn, dry_run=False) == IdRepair(
        scanned=2, renamed=0, replies=1, merged=((newer, older),))
    assert _ids(db_conn) == {older: SHARED_ID}


@pytest.mark.parametrize("newer_uid", [9, 2], ids=["newer higher", "newer lower"])
def test_two_copies_in_one_folder_keep_the_later_uid(
    db_conn, account, tmp_path, newer_uid,
) -> None:
    """A label row holds one UID per folder; sync keeps the last one it saw."""
    older = _store(db_conn, tmp_path, account, uid=5, flags=["five"])
    _pad(db_conn, older)
    _store(db_conn, tmp_path, account, uid=newer_uid, flags=["newer"])

    repair_message_ids(db_conn, dry_run=False)

    expected = (9, ["newer"]) if newer_uid == 9 else (5, ["five"])
    assert _labels(db_conn) == [(older, "INBOX", *expected)]


@pytest.mark.parametrize("batch_rows", [1, 5000])
@pytest.mark.parametrize("dry_run", [True, False])
def test_rows_padded_differently_are_one_mail_too(
    db_conn, account, tmp_path, monkeypatch, dry_run, batch_rows,
) -> None:
    """Neither has the clean id, so only the repair of the first makes them a pair."""
    monkeypatch.setattr(message_id_repair, "BATCH_ROWS", batch_rows)
    older = _store(db_conn, tmp_path, account)
    _pad(db_conn, older)
    newer = _store(db_conn, tmp_path, account, folder="Work")
    _pad(db_conn, newer, f"\t{SHARED_ID}")

    assert repair_message_ids(db_conn, dry_run=dry_run) == IdRepair(
        scanned=2, renamed=1, replies=0, merged=((newer, older),))


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("clean", [0, 2], ids=["oldest clean", "newest clean"])
def test_three_copies_become_the_oldest(
    db_conn, account, tmp_path, clean, dry_run,
) -> None:
    rows = []
    for uid, folder in enumerate(("INBOX", "Work", "Late"), start=1):
        rows.append(_store(db_conn, tmp_path, account, folder=folder, uid=uid))
        _pad(db_conn, rows[-1], " " * uid + SHARED_ID)
    _pad(db_conn, rows[clean], SHARED_ID)
    oldest, *others = rows

    result = repair_message_ids(db_conn, dry_run=dry_run)

    assert (result.renamed, dict(result.merged)) == (0, dict.fromkeys(others, oldest))
    if not dry_run:
        assert _ids(db_conn) == {oldest: SHARED_ID}
        assert _labels(db_conn) == [
            (oldest, "INBOX", 1, []), (oldest, "Late", 3, []), (oldest, "Work", 2, [])]


def test_a_blank_id_is_merged_with_the_copy_that_has_none(
    db_conn, account, tmp_path,
) -> None:
    """Both would be NULL with the same bytes, which the index refuses: a run
    that did not look would stop at this row every time."""
    raw = mail(message_id=None)
    older = _store(db_conn, tmp_path, account, raw)
    _pad(db_conn, older, " <> ")
    newer = _store(db_conn, tmp_path, account, raw, folder="Work", uid=2)
    other = _store(db_conn, tmp_path, account, mail(message_id=None, subject="Other"), uid=3)

    assert repair_message_ids(db_conn, dry_run=False).merged == ((newer, older),)
    assert _ids(db_conn) == {older: None, other: None}
    assert _labels(db_conn) == [
        (older, "INBOX", 1, []), (older, "Work", 2, []), (other, "INBOX", 3, [])]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("both_padded", [True, False])
def test_another_mail_with_the_same_id_is_not_merged(
    db_conn, account, tmp_path, both_padded, dry_run,
) -> None:
    """Only identical bytes are merged: deleting anything else could lose mail (#503)."""
    first = _store(db_conn, tmp_path, account)
    _pad(db_conn, first)
    second = _store(db_conn, tmp_path, account, mail(subject="Other", date=LATER), uid=2)
    if both_padded:
        _pad(db_conn, second)

    result = repair_message_ids(db_conn, dry_run=dry_run)

    assert (result.renamed, result.merged) == (1 + both_padded, ())
    if not dry_run:
        assert _ids(db_conn) == {first: SHARED_ID, second: SHARED_ID}


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("both_padded", [True, False])
def test_the_same_mail_of_another_account_is_not_merged(
    db_conn, account, tmp_path, both_padded, dry_run,
) -> None:
    mine = _store(db_conn, tmp_path, account)
    _pad(db_conn, mine)
    theirs = _store(db_conn, tmp_path, _add_account(db_conn, "b"))
    if both_padded:
        _pad(db_conn, theirs)

    result = repair_message_ids(db_conn, dry_run=dry_run)

    assert (result.renamed, result.merged) == (1 + both_padded, ())
    if not dry_run:
        assert _ids(db_conn) == {mine: SHARED_ID, theirs: SHARED_ID}


def test_in_reply_to_is_repaired_also_where_the_message_id_is_clean(
    db_conn, account, tmp_path,
) -> None:
    clean, padded = _store(db_conn, tmp_path, account), _store(
        db_conn, tmp_path, account, OTHER, uid=2)
    _pad(db_conn, padded, f" {OTHER_ID}")
    db_conn.execute("UPDATE messages SET in_reply_to = ' <root@x>'")
    db_conn.commit()

    result = repair_message_ids(db_conn, dry_run=False)

    assert result == IdRepair(scanned=2, renamed=1, replies=2, merged=())
    assert _ids(db_conn) == {clean: SHARED_ID, padded: OTHER_ID}
    assert db_conn.execute("SELECT DISTINCT in_reply_to FROM messages").fetchall() == [
        ("<root@x>",)]


def test_the_removed_row_takes_its_search_rows_along_and_no_others(
    db_conn, pair,
) -> None:
    for row in pair:
        db_conn.execute(
            "WITH c AS (INSERT INTO message_chunks (message_id, kind, chunk_idx, text,"
            " token_count) VALUES (%s, 'body', 0, 't', 1) RETURNING id)"
            " INSERT INTO failed_embeddings (chunk_table, chunk_id, error_class,"
            " error_message) SELECT t, id, 'E', 'e' FROM c,"
            " unnest(ARRAY['message_chunks', 'attachment_chunks']) t", (row,))
    chunks = dict(db_conn.execute("SELECT message_id, id FROM message_chunks").fetchall())
    db_conn.commit()

    repair_message_ids(db_conn, dry_run=False)

    older, newer = (chunks[row] for row in pair)
    assert db_conn.execute("SELECT id FROM message_chunks").fetchall() == [(older,)]
    # The chunks of an attachment are numbered on their own.
    assert set(db_conn.execute("SELECT chunk_table, chunk_id FROM failed_embeddings")) == {
        ("message_chunks", older), ("attachment_chunks", older),
        ("attachment_chunks", newer)}


def test_a_second_run_changes_nothing(db_conn, pair) -> None:
    repair_message_ids(db_conn, dry_run=False)
    assert repair_message_ids(db_conn, dry_run=False) == IdRepair(
        scanned=1, renamed=0, replies=0, merged=())


def test_a_dry_run_reports_the_same_and_writes_nothing(
    db_conn, pair, account, tmp_path,
) -> None:
    _pad(db_conn, _store(db_conn, tmp_path, account, OTHER, uid=2), f" {OTHER_ID}")
    db_conn.execute("UPDATE messages SET in_reply_to = ' <root@x>'")
    db_conn.commit()
    before = _ids(db_conn), _labels(db_conn)

    dry = repair_message_ids(db_conn, dry_run=True)

    assert (_ids(db_conn), _labels(db_conn)) == before
    assert dry == repair_message_ids(db_conn, dry_run=False)
    assert (dry.renamed, len(dry.merged), dry.replies) == (1, 1, 2)


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_counts_do_not_depend_on_where_a_batch_ends(
    db_conn, pair, monkeypatch, dry_run,
) -> None:
    """A real run never reads a removed row in a later batch. In this one, and
    in a dry run, it does."""
    monkeypatch.setattr(message_id_repair, "BATCH_ROWS", 1)
    assert repair_message_ids(db_conn, dry_run=dry_run).scanned == 1


def test_every_batch_is_read(db_conn, account, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(message_id_repair, "BATCH_ROWS", 2)
    for n in range(5):
        _pad(db_conn, _store(db_conn, tmp_path, account, mail(message_id=f"<{n}@x>"),
                             uid=n + 1), f" <{n}@x>")
    result = repair_message_ids(db_conn, dry_run=False)
    assert (result.scanned, result.renamed) == (5, 5)


def test_an_interrupted_run_keeps_what_it_did(
    db_conn, db_dsn, account, pair, tmp_path, monkeypatch,
) -> None:
    last = _store(db_conn, tmp_path, account, OTHER, uid=2)
    _pad(db_conn, last, f" {OTHER_ID}")

    def _stop(cur, **_):
        raise RuntimeError("stop")

    monkeypatch.setattr(message_id_repair, "_write_ids", _wrap_second(
        message_id_repair._write_ids, _stop))
    with pytest.raises(RuntimeError), psycopg.connect(db_dsn) as conn:
        repair_message_ids(conn, dry_run=False)

    assert _ids(db_conn) == {pair[0]: SHARED_ID, last: f" {OTHER_ID}"}


def _wrap_second(first, second):
    calls = iter((first, second))
    return lambda cur, **kwargs: next(calls)(cur, **kwargs)


def test_a_row_that_vanished_since_the_lookup_deletes_nothing(db_conn, pair) -> None:
    """Another run got there first. Deleting on a stale lookup could take the
    last copy of a mail."""
    older, newer = pair
    with db_conn.cursor() as cur:
        assert not message_id_repair._merge(cur, keep=newer + 1, drop=newer)
    db_conn.commit()
    assert set(_ids(db_conn)) == {older, newer}


def test_a_pair_that_changed_under_the_run_is_counted_and_left_alone(
    db_conn, pair, monkeypatch, caplog,
) -> None:
    before = _ids(db_conn), _labels(db_conn)
    monkeypatch.setattr(message_id_repair, "_merge", lambda cur, **_: False)
    named: list[tuple[int, int]] = []

    result = repair_message_ids(
        db_conn, dry_run=False, on_merge=lambda *merged: named.append(merged))

    assert (result.skipped, result.renamed, result.merged, named) == (1, 0, (), [])
    assert (_ids(db_conn), _labels(db_conn)) == before
    assert str(pair[0]) in caplog.text


def test_a_row_deleted_before_its_turn_is_not_counted_as_repaired(
    db_conn, account, tmp_path, monkeypatch,
) -> None:
    first = _store(db_conn, tmp_path, account)
    second = _store(db_conn, tmp_path, account, OTHER, uid=2)
    _pad(db_conn, first)
    _pad(db_conn, second, f" {OTHER_ID}")
    write = message_id_repair._write_ids

    def _write_and_delete_the_other(cur, **kwargs):
        cur.execute("DELETE FROM messages WHERE id = %s", (second,))
        return write(cur, **kwargs)

    monkeypatch.setattr(message_id_repair, "_write_ids", _write_and_delete_the_other)
    result = repair_message_ids(db_conn, dry_run=False)
    assert (result.renamed, result.skipped) == (1, 1)


def test_a_label_the_daemon_is_storing_on_the_removed_row_survives(
    db_conn, db_dsn, pair, account,
) -> None:
    """The DELETE cascades to labels; without the lock it would take along one
    committed after the merge read them."""
    older, newer = pair
    folder = _mailbox(db_conn, account, "Late")
    db_conn.commit()
    with (psycopg.connect(db_dsn) as daemon, psycopg.connect(db_dsn) as conn,
          ThreadPoolExecutor(max_workers=1) as pool):
        sync.upsert_label(daemon, message_db_id=newer, mailbox_id=folder, uid=1, flags=[])
        run = pool.submit(repair_message_ids, conn, dry_run=False)
        try:
            _wait_until_blocked(db_conn, conn.info.backend_pid)
        finally:
            daemon.commit()
        assert run.result(timeout=BLOCKED_TIMEOUT_S).merged == ((newer, older),)
    assert (older, "Late", 1, []) in _labels(db_conn)


def _wait_until_blocked(conn: psycopg.Connection, pid: int) -> None:
    deadline = time.monotonic() + BLOCKED_TIMEOUT_S
    while time.monotonic() < deadline:
        row = conn.execute("SELECT cardinality(pg_blocking_pids(%s))", (pid,)).fetchone()
        conn.commit()
        assert row is not None
        if row[0]:
            return
        time.sleep(0.01)
    pytest.fail("the repair never waited for the other session")


def test_the_command_names_what_it_merged(db_conn, cli_config, pair) -> None:
    older, newer = pair
    dry = CliRunner().invoke(main, ["repair-message-ids", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert f"message {newer} would be merged into {older}" in dry.output
    assert "would repair 0 Message-Ids and 0 In-Reply-Tos" in dry.output

    real = CliRunner().invoke(main, ["repair-message-ids"])
    assert real.exit_code == 0, real.output
    assert f"message {newer} merged into {older}" in real.output
    assert set(_ids(db_conn)) == {older}


def test_the_command_reports_every_count(db_conn, cli_config, pair, account, tmp_path) -> None:
    clean = _store(db_conn, tmp_path, account, mail(message_id="<clean@x>"), uid=2)
    for n in range(2):
        _pad(db_conn, _store(db_conn, tmp_path, account, mail(message_id=f"<{n}@x>"),
                             uid=n + 3), f" <{n}@x>")
    db_conn.execute("UPDATE messages SET in_reply_to = ' <root@x>' WHERE id <> %s", (clean,))
    db_conn.commit()

    counts = "2 Message-Ids and 3 In-Reply-Tos on 4 messages; copies"
    dry = CliRunner().invoke(main, ["repair-message-ids", "--dry-run"])
    assert f"would repair {counts} to be merged: 1\n" in dry.output
    real = CliRunner().invoke(main, ["repair-message-ids"])
    assert f"repaired {counts} merged: 1\n" in real.output


def test_a_merge_that_fails_halfway_changes_and_names_nothing(
    db_conn, cli_config, pair, monkeypatch,
) -> None:
    """The labels are off the newer row by then; a commit in between, or a
    connection that commits each statement, would lose its folders."""
    before = _ids(db_conn), _labels(db_conn)
    db_conn.commit()

    def _stop(cur, **_):
        raise psycopg.errors.UniqueViolation("x")

    monkeypatch.setattr(message_id_repair, "_write_ids", _stop)
    result = CliRunner().invoke(main, ["repair-message-ids"])

    assert result.exit_code == 1
    assert "merged into" not in result.output
    assert (_ids(db_conn), _labels(db_conn)) == before


def test_the_command_fails_when_it_left_something_alone(
    db_conn, cli_config, pair, monkeypatch,
) -> None:
    monkeypatch.setattr(message_id_repair, "_merge", lambda cur, **_: False)
    result = CliRunner().invoke(main, ["repair-message-ids"])
    assert result.exit_code == 1
    assert "copies merged: 0" in result.output
    assert "re-run repair-message-ids" in result.output


def test_without_migration_0042_the_command_says_to_apply_it(
    db_conn, cli_config, account, tmp_path,
) -> None:
    """The index 0042 drops allows one row per id, so a re-run never helps."""
    _pad(db_conn, _store(db_conn, tmp_path, account))
    _store(db_conn, tmp_path, account, mail(subject="Other", date=LATER), uid=2)
    db_conn.execute("CREATE UNIQUE INDEX messages_acct_msgid_uniq"
                    " ON messages (account_id, message_id) WHERE message_id IS NOT NULL")
    db_conn.commit()
    try:
        result = CliRunner().invoke(main, ["repair-message-ids"])
    finally:
        db_conn.execute("DROP INDEX messages_acct_msgid_uniq")
        db_conn.commit()
    assert result.exit_code == 1
    assert "localmail init-db" in result.output
    assert "re-run" not in result.output


def test_a_stopped_command_has_named_what_it_merged(
    db_conn, cli_config, pair, account, tmp_path, monkeypatch,
) -> None:
    """The removed row is in no other output: the next run does not see it."""
    older, newer = pair
    _pad(db_conn, _store(db_conn, tmp_path, account, OTHER, uid=2), f" {OTHER_ID}")

    def _stop(cur, **_):
        raise psycopg.errors.UniqueViolation("x")

    monkeypatch.setattr(message_id_repair, "_write_ids", _wrap_second(
        message_id_repair._write_ids, _stop))
    result = CliRunner().invoke(main, ["repair-message-ids"])
    assert result.exit_code == 1
    assert f"message {newer} merged into {older}" in result.output


@pytest.mark.parametrize(
    "error", [psycopg.errors.DeadlockDetected, psycopg.errors.UniqueViolation])
def test_the_command_asks_to_be_run_again_when_the_daemon_got_in_its_way(
    db_conn, cli_config, monkeypatch, error,
) -> None:
    def _raise(conn, *, dry_run, on_merge):
        raise error("x")

    monkeypatch.setattr(message_id_repair, "repair_message_ids", _raise)
    result = CliRunner().invoke(main, ["repair-message-ids"])
    assert result.exit_code == 1
    assert "re-run repair-message-ids" in result.output
