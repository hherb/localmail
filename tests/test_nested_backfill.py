# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""``localmail backfill-nested-attachments`` (#484)."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import psycopg
import pytest
from click.testing import CliRunner
from psycopg.types.json import Jsonb

from localmail import nested_backfill, sync
from localmail.api.messages import get_message
from localmail.attachments import blob_path, write_attachments
from localmail.cli import main
from localmail.nested_backfill import (
    NestedBackfill,
    backfill_nested,
    entries_to_append,
)
from localmail.parser import parse_message
from localmail.search.attachment_presence import HAS_ATTACHMENT_SQL

from . import _eml

_LOGO = {"filename": "logo.png", "sha256": "ab" * 32, "content_id": "logo@x"}
_PDF = {"filename": "invoice.pdf", "sha256": "cd" * 32}


# --- the pure half -----------------------------------------------------------


def test_everything_is_appended_to_a_message_that_holds_none_of_it() -> None:
    assert entries_to_append([_PDF], [_LOGO]) == [_LOGO]


def test_nothing_is_appended_twice() -> None:
    assert entries_to_append([_PDF, _LOGO], [_LOGO]) == []


def test_the_embedded_mark_does_not_make_an_entry_a_different_one() -> None:
    """The stored entry carries the mark; the one computed from the mail
    does not yet."""
    assert entries_to_append([{**_LOGO, "embedded": True}], [_LOGO]) == []


def test_entries_are_counted_not_merely_looked_up() -> None:
    """A mail may carry the same image twice under one name and id."""
    assert entries_to_append([_LOGO], [_LOGO, _LOGO]) == [_LOGO]
    assert entries_to_append([_LOGO, _LOGO], [_LOGO, _LOGO]) == []


def test_a_different_name_or_id_is_a_different_entry() -> None:
    renamed = {**_LOGO, "filename": "other.png"}
    no_cid = {k: v for k, v in _LOGO.items() if k != "content_id"}
    assert entries_to_append([_LOGO], [renamed, no_cid]) == [renamed, no_cid]


def test_malformed_stored_entries_are_ignored() -> None:
    odd = ["text", 7, None, {"filename": ["x"], "sha256": {"a": 1}}]
    assert entries_to_append(odd, [_LOGO]) == [_LOGO]


# --- against a database ------------------------------------------------------

#: fixture name -> raw mail. Three shapes that gain a part, three that do not.
_MAILS: dict[str, bytes] = {
    "nested": _eml.html_nested_related(),
    "nested_pdf": _eml.html_nested_related(with_pdf=True),
    "nested_html_only": _eml.html_nested_related(with_text=False),
    "top_level": _eml.html_related_logo_only(),
    "mixed_parts": _eml.html_with_mixed_parts(),
    "plain": _eml.plain(),
}
_GAINING = ("nested", "nested_pdf", "nested_html_only")
_LOGO_BYTES = _eml.NESTED_LOGO_BYTES
#: All three nested fixtures carry the same logo: one new blob.
_RESULT = NestedBackfill(scanned=len(_MAILS), changed=3, parts=3, new_blobs=1,
                         new_bytes=len(_LOGO_BYTES), newly_with_attachments=0,
                         unparsable=0)


def _account(conn: psycopg.Connection) -> tuple[int, int]:
    """The test account and its mailbox, created on first use."""
    with conn.cursor() as cur:
        cur.execute("SELECT account_id, id FROM mailboxes")
        found = cur.fetchone()
        if found is not None:
            return found[0], found[1]
        cur.execute("INSERT INTO accounts (name, email_address, imap_host, auth_method)"
                    " VALUES ('a', 'a@x', 'h', 'password') RETURNING id")
        acct = cur.fetchone()
        assert acct is not None
        cur.execute("INSERT INTO mailboxes (account_id, name) VALUES (%s, 'INBOX')"
                    " RETURNING id", (acct[0],))
        mailbox = cur.fetchone()
        assert mailbox is not None
    return acct[0], mailbox[0]


def _store(
    conn, root: Path, mails: dict[str, bytes], *, first_uid: int = 1,
) -> dict[str, int]:
    acct, mailbox = _account(conn)
    ids = {
        name: sync.process_one_message(
            conn, account_id=acct, mailbox_id=mailbox, uid=uid, raw=raw,
            flags=[], attachments_root=root)[0]
        for uid, (name, raw) in enumerate(mails.items(), start=first_uid)
    }
    conn.commit()
    return ids


def _body_html(conn: psycopg.Connection, message_id: int) -> str:
    """The message's HTML as the reading pane gets it."""
    acct, _ = _account(conn)
    html = get_message(conn, message_id, allowed_account_ids=[acct])["body_html"]
    conn.rollback()
    assert isinstance(html, str)
    return html


@pytest.fixture
def old_archive(db_conn, tmp_path, monkeypatch) -> dict[str, int]:
    """The fixtures as a pre-#484 release stored them: the parser then saw no
    nested part at all."""
    with monkeypatch.context() as m:
        m.setattr("localmail.parser.nested_related_parts", lambda msg, body: [])
        return _store(db_conn, tmp_path, _MAILS)


def _stored(conn: psycopg.Connection, ids: dict[str, int]) -> dict[str, object]:
    with conn.cursor() as cur:
        cur.execute("SELECT id, attachments FROM messages")
        by_id = dict(cur.fetchall())
    conn.rollback()
    return {name: by_id[mid] for name, mid in ids.items()}


def _as_the_writer_stores_it(conn, root: Path) -> dict[str, object]:
    """What the current writer makes of each fixture."""
    rows = {name: write_attachments(conn, parse_message(raw), root=root)
            for name, raw in _MAILS.items()}
    conn.rollback()
    return rows


def test_the_fixture_really_is_an_old_archive(db_conn, old_archive, tmp_path) -> None:
    stored = _stored(db_conn, old_archive)
    assert stored["nested"] == [] and stored["nested_html_only"] == []
    assert [e["filename"] for e in stored["nested_pdf"]] == ["invoice.pdf"]
    assert not blob_path(tmp_path, _sha(_LOGO_BYTES)).exists()


def _sha(payload: bytes) -> str:
    import hashlib
    return hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize("batch_rows", [1, 2, 100])
def test_an_old_message_ends_up_stored_exactly_as_a_new_one(
    db_conn, old_archive, tmp_path, monkeypatch, batch_rows,
) -> None:
    """The whole contract: after the backfill nothing tells an old row from
    one the current writer stored, for every shape."""
    monkeypatch.setattr(nested_backfill, "BATCH_ROWS", batch_rows)
    assert backfill_nested(db_conn, root=tmp_path, dry_run=False) == _RESULT
    after = _stored(db_conn, old_archive)
    assert after == _as_the_writer_stores_it(db_conn, tmp_path)
    assert [e["filename"] for e in after["nested_pdf"]] == ["invoice.pdf", "logo.png"]


def test_the_bytes_and_the_blob_row_are_stored(db_conn, old_archive, tmp_path) -> None:
    backfill_nested(db_conn, root=tmp_path, dry_run=False)
    sha = _sha(_LOGO_BYTES)
    assert blob_path(tmp_path, sha).read_bytes() == _LOGO_BYTES
    with db_conn.cursor() as cur:
        cur.execute("SELECT mime_type, size_bytes FROM attachment_blobs"
                    " WHERE sha256 = %s", (bytes.fromhex(sha),))
        assert cur.fetchall() == [("image/png", len(_LOGO_BYTES))]


def test_the_reading_pane_can_show_the_image_afterwards(
    db_conn, old_archive, tmp_path,
) -> None:
    """What #484 is about: the ``cid:`` reference resolves."""
    assert "/v1/attachments/" not in _body_html(db_conn, old_archive["nested"])
    backfill_nested(db_conn, root=tmp_path, dry_run=False)
    assert (f'src="/v1/attachments/{_sha(_LOGO_BYTES)}"'
            in _body_html(db_conn, old_archive["nested"]))


def test_a_logo_does_not_start_counting_as_an_attachment(
    db_conn, old_archive, tmp_path,
) -> None:
    backfill_nested(db_conn, root=tmp_path, dry_run=False)
    with db_conn.cursor() as cur:
        cur.execute(f"SELECT m.id, {HAS_ATTACHMENT_SQL} FROM messages m")
        has = dict(cur.fetchall())
    assert {name: has[mid] for name, mid in old_archive.items()} == {
        "nested": False, "nested_pdf": True, "nested_html_only": False,
        "top_level": False, "mixed_parts": True, "plain": False}


def test_a_nested_part_the_body_does_not_show_starts_counting(
    db_conn, tmp_path, monkeypatch,
) -> None:
    """A file nested beside the HTML is a file the sender sent."""
    raw = _eml.html_nested_related().replace(b"cid:logo@x", b"cid:other@x")
    with monkeypatch.context() as m:
        m.setattr("localmail.parser.nested_related_parts", lambda msg, body: [])
        _store(db_conn, tmp_path, {"unshown": raw})
    result = backfill_nested(db_conn, root=tmp_path, dry_run=False)
    assert (result.changed, result.newly_with_attachments) == (1, 1)


def test_a_nested_image_is_judged_by_its_own_type_as_the_writer_judges_it(
    db_conn, tmp_path, monkeypatch,
) -> None:
    """A blob row keeps the type of whichever mail brought the bytes first.
    On the DGX 15 messages carry a nameless nested PNG whose bytes the archive
    first met as ``text/plain``; read off the blob row they would have started
    counting as attachments, where the writer, which has the part, marks them."""
    raw = _eml.html_nested_related(logo_name=None)
    with db_conn.cursor() as cur:
        cur.execute("INSERT INTO attachment_blobs (sha256, path, mime_type, size_bytes)"
                    " VALUES (%s, '/nonexistent', 'text/plain', %s)",
                    (bytes.fromhex(_sha(_LOGO_BYTES)), len(_LOGO_BYTES)))
    with monkeypatch.context() as m:
        m.setattr("localmail.parser.nested_related_parts", lambda msg, body: [])
        ids = _store(db_conn, tmp_path, {"nameless": raw})
    result = backfill_nested(db_conn, root=tmp_path, dry_run=False)
    assert (result.changed, result.newly_with_attachments) == (1, 0)
    stored = _stored(db_conn, ids)["nameless"]
    assert stored == write_attachments(db_conn, parse_message(raw), root=tmp_path)
    assert [(e["filename"], e.get("embedded")) for e in stored] == [("attachment", True)]
    db_conn.rollback()


def test_every_missing_part_of_a_message_is_stored_and_counted(
    db_conn, tmp_path, monkeypatch,
) -> None:
    raw = _eml.html_nested_related(second_logo=True)
    with monkeypatch.context() as m:
        m.setattr("localmail.parser.nested_related_parts", lambda msg, body: [])
        ids = _store(db_conn, tmp_path, {"two": raw})
    result = backfill_nested(db_conn, root=tmp_path, dry_run=False)
    assert (result.changed, result.parts, result.new_blobs) == (1, 2, 2)
    assert [e["filename"] for e in _stored(db_conn, ids)["two"]] == [
        "logo.png", "second.png"]


def test_only_the_parts_a_message_lacks_are_appended(db_conn, tmp_path) -> None:
    """A message holding one of its two nested parts gains the other, once."""
    raw = _eml.html_nested_related(second_logo=True)
    ids = _store(db_conn, tmp_path, {"two": raw})
    whole = _stored(db_conn, ids)["two"]
    assert isinstance(whole, list) and len(whole) == 2
    with db_conn.cursor() as cur:
        cur.execute("UPDATE messages SET attachments = %s WHERE id = %s",
                    (Jsonb(whole[:1]), ids["two"]))
    db_conn.commit()
    result = backfill_nested(db_conn, root=tmp_path, dry_run=False)
    assert (result.changed, result.parts, result.new_blobs) == (1, 1, 0)
    assert _stored(db_conn, ids)["two"] == whole


def test_a_second_run_changes_nothing(db_conn, old_archive, tmp_path) -> None:
    backfill_nested(db_conn, root=tmp_path, dry_run=False)
    again = backfill_nested(db_conn, root=tmp_path, dry_run=False)
    assert again == replace(_RESULT, changed=0, parts=0, new_blobs=0, new_bytes=0)


def test_a_message_the_current_writer_stored_is_left_alone(db_conn, tmp_path) -> None:
    ids = _store(db_conn, tmp_path, _MAILS)
    before = _stored(db_conn, ids)
    result = backfill_nested(db_conn, root=tmp_path, dry_run=False)
    assert (result.changed, result.parts) == (0, 0)
    assert _stored(db_conn, ids) == before


def test_a_dry_run_reports_the_same_and_writes_nothing(
    db_conn, old_archive, tmp_path,
) -> None:
    before = _stored(db_conn, old_archive)
    assert backfill_nested(db_conn, root=tmp_path, dry_run=True) == _RESULT
    assert _stored(db_conn, old_archive) == before
    assert not blob_path(tmp_path, _sha(_LOGO_BYTES)).exists()
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM attachment_blobs WHERE sha256 = %s",
                    (bytes.fromhex(_sha(_LOGO_BYTES)),))
        assert cur.fetchone() == (0,)


def test_bytes_already_in_the_archive_are_not_counted_as_new(
    db_conn, tmp_path, monkeypatch,
) -> None:
    """The same logo arrives with every mail of its sender."""
    newer = _MAILS["nested"].replace(b"<nested-0100@", b"<nested-newer@")
    assert newer != _MAILS["nested"]
    _store(db_conn, tmp_path, {"stored_by_this_version": newer})
    with monkeypatch.context() as m:
        m.setattr("localmail.parser.nested_related_parts", lambda msg, body: [])
        _store(db_conn, tmp_path, {"nested": _MAILS["nested"]}, first_uid=2)
    result = backfill_nested(db_conn, root=tmp_path, dry_run=False)
    assert (result.changed, result.parts) == (1, 1)
    assert (result.new_blobs, result.new_bytes) == (0, 0)


def test_an_interrupted_run_keeps_the_finished_batches(
    db_conn, old_archive, tmp_path, monkeypatch,
) -> None:
    monkeypatch.setattr(nested_backfill, "BATCH_ROWS", 1)
    real, calls = nested_backfill.parse_nested_attachments, []

    def _fail_on_second(raw):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(raw)

    monkeypatch.setattr(nested_backfill, "parse_nested_attachments", _fail_on_second)
    with pytest.raises(KeyboardInterrupt):
        backfill_nested(db_conn, root=tmp_path, dry_run=False)
    db_conn.rollback()
    stored = _stored(db_conn, old_archive)
    assert [e["filename"] for e in stored["nested"]] == ["logo.png"]
    assert [e["filename"] for e in stored["nested_pdf"]] == ["invoice.pdf"]


def test_a_mail_that_no_longer_parses_is_counted_and_skipped(
    db_conn, old_archive, tmp_path, monkeypatch, caplog,
) -> None:
    """It parsed when it was stored, possibly on another interpreter (#314).
    One such mail must not stop the run, nor go unreported."""
    real, calls = nested_backfill.parse_nested_attachments, []

    def _fail_on_first(raw):
        calls.append(1)
        if len(calls) == 1:
            raise IndexError("list index out of range")
        return real(raw)

    monkeypatch.setattr(nested_backfill, "parse_nested_attachments", _fail_on_first)
    with caplog.at_level("WARNING", logger="localmail.nested_backfill"):
        result = backfill_nested(db_conn, root=tmp_path, dry_run=False)
    assert result == replace(_RESULT, changed=2, parts=2, unparsable=1)
    assert _stored(db_conn, old_archive)["nested"] == []
    [record] = caplog.records
    assert f"message {old_archive['nested']}" in record.getMessage()
    assert "IndexError" in record.getMessage()


def test_a_column_that_is_not_an_array_is_left_alone(
    db_conn, old_archive, tmp_path,
) -> None:
    with db_conn.cursor() as cur:
        cur.execute("UPDATE messages SET attachments = %s WHERE id = %s",
                    (Jsonb({"odd": 1}), old_archive["nested"]))
    db_conn.commit()
    result = backfill_nested(db_conn, root=tmp_path, dry_run=False)
    assert result == replace(_RESULT, changed=2, parts=2, new_blobs=1)
    assert _stored(db_conn, old_archive)["nested"] == {"odd": 1}


# --- the command -------------------------------------------------------------


def _run_command(db_dsn, tmp_path, *flags):
    config = tmp_path / "config.toml"
    config.write_text(f'[database]\ndsn = "{db_dsn}"\n'
                      f'[attachments]\nroot = "{tmp_path}"\n')
    return CliRunner().invoke(
        main, ["--config", str(config), "backfill-nested-attachments", *flags])


@pytest.mark.parametrize("flags, verb", [([], "stored"), (["--dry-run"], "would store")])
def test_the_command_reports_what_it_did(
    db_conn, db_dsn, old_archive, tmp_path, flags, verb,
) -> None:
    before = _stored(db_conn, old_archive)
    result = _run_command(db_dsn, tmp_path, *flags)
    assert result.exit_code == 0, result.output
    assert result.stdout == (
        f"{verb} 3 nested parts on 3 of {len(_MAILS)} messages; "
        f"new blobs: 1 ({len(_LOGO_BYTES)} bytes)\n")
    assert (_stored(db_conn, old_archive) == before) is bool(flags)
    assert blob_path(tmp_path, _sha(_LOGO_BYTES)).exists() is (not flags)


def test_the_command_names_what_it_could_not_read_and_what_now_counts(
    db_dsn, old_archive, tmp_path, monkeypatch,
) -> None:
    monkeypatch.setattr(
        nested_backfill, "backfill_nested",
        lambda conn, *, root, dry_run: replace(
            _RESULT, newly_with_attachments=4, unparsable=2))
    result = _run_command(db_dsn, tmp_path)
    assert "messages that now count as having attachments: 4\n" in result.stdout
    assert ("messages that could not be parsed, left as they were: 2 (see the log)\n"
            in result.stdout)


def test_the_command_names_the_remedy_on_contention(
    db_dsn, old_archive, tmp_path, monkeypatch,
) -> None:
    def _contended(*args, **kwargs):
        raise psycopg.errors.DeadlockDetected("deadlock detected")

    monkeypatch.setattr(nested_backfill, "backfill_nested", _contended)
    result = _run_command(db_dsn, tmp_path)
    assert result.exit_code == 1
    assert "DeadlockDetected" in result.stderr
    assert "finished batches are kept; re-run" in result.stderr
