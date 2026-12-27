# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""``backfill-embedded-attachments`` judges a part by its own MIME type (#487).

An ``attachment_blobs`` row keeps the type of whichever mail brought those
bytes first. The writer and ``backfill-nested-attachments`` read the part's
own; this command read the row's, so run after the nested backfill it would
have taken the mark off 23 nameless images on the DGX.
"""
from __future__ import annotations

import hashlib
import logging
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import psycopg
import pytest
from click.testing import CliRunner
from psycopg.types.json import Jsonb

from localmail import embedded_backfill, sync
from localmail.attachments import write_attachments
from localmail.cli import main
from localmail.embedded_backfill import backfill_embedded, with_own_types
from localmail.embedded_images import Blob, is_embedded
from localmail.nested_backfill import backfill_nested
from localmail.parser import parse_message

from . import _eml

_PNG = ("image", "png")
_OCTETS = ("application", "octet-stream")


def _nameless_shown(kind: tuple[str, str], payload: bytes) -> bytes:
    """``related[html, <part>]``: the body shows the part, which has a type
    and a Content-ID but no file name, as most inline images do."""
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Nameless"
    msg["Message-Id"] = f"<nameless-{payload.decode()}@example.com>"
    msg.set_content('<p>Hi</p><img src="cid:logo@x">', subtype="html")
    msg.add_related(payload, maintype=kind[0], subtype=kind[1], cid="<logo@x>")
    return msg.as_bytes()


def _first_stored_as(conn: psycopg.Connection, payload: bytes, mime: str) -> None:
    """Another mail brought these bytes first, under ``mime``."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO attachment_blobs (sha256, path, mime_type, size_bytes)"
                    " VALUES (%s, '/nonexistent', %s, %s)",
                    (hashlib.sha256(payload).digest(), mime, len(payload)))


def _store(conn: psycopg.Connection, root: Path, mails: dict[str, bytes]) -> dict[str, int]:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO accounts (name, email_address, imap_host, auth_method)"
                    " VALUES ('a', 'a@x', 'h', 'password') RETURNING id")
        acct = cur.fetchone()
        assert acct is not None
        cur.execute("INSERT INTO mailboxes (account_id, name) VALUES (%s, 'INBOX')"
                    " RETURNING id", (acct[0],))
        mailbox = cur.fetchone()
        assert mailbox is not None
    ids = {
        name: sync.process_one_message(
            conn, account_id=acct[0], mailbox_id=mailbox[0], uid=uid, raw=raw,
            flags=[], attachments_root=root)[0]
        for uid, (name, raw) in enumerate(mails.items(), start=1)
    }
    conn.commit()
    return ids


def _stored(conn: psycopg.Connection, ids: dict[str, int]) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("SELECT id, attachments FROM messages")
        by_id = dict(cur.fetchall())
    conn.rollback()
    return {name: by_id[mid] for name, mid in ids.items()}


def _strip_marks(conn: psycopg.Connection) -> None:
    """Leave every message as a release before #365 stored it."""
    with conn.cursor() as cur:
        cur.execute("SELECT id, attachments FROM messages")
        for message_id, entries in cur.fetchall():
            bare = [{k: v for k, v in e.items() if k != "embedded"} for e in entries]
            cur.execute("UPDATE messages SET attachments = %s WHERE id = %s",
                        (Jsonb(bare), message_id))
    conn.commit()


@pytest.mark.parametrize("own, row_type, marked", [
    # #487 as found: an image whose bytes the archive first met as text.
    (_PNG, "text/plain", True),
    # The reverse: a document whose bytes first arrived called an image.
    (_OCTETS, "image/png", False),
])
def test_a_part_is_judged_by_its_own_type_as_the_writer_judges_it(
    db_conn, tmp_path, own, row_type, marked,
) -> None:
    raw = _nameless_shown(own, b"payload")
    _first_stored_as(db_conn, b"payload", row_type)
    ids = _store(db_conn, tmp_path, {"m": raw})
    written = _stored(db_conn, ids)["m"]
    assert [is_embedded(e) for e in written] == [marked]

    _strip_marks(db_conn)
    result = backfill_embedded(db_conn, dry_run=False)
    assert _stored(db_conn, ids)["m"] == written
    assert (result.changed, result.only_embedded) == (int(marked), int(marked))
    assert backfill_embedded(db_conn, dry_run=False).changed == 0


@pytest.mark.parametrize("dry_run", [True, False])
def test_after_the_nested_backfill_it_has_nothing_to_change(
    db_conn, tmp_path, monkeypatch, dry_run,
) -> None:
    """The issue's acceptance: writer and both backfills agree on a nameless
    nested image whose bytes were first stored as ``text/plain``."""
    raw = _eml.html_nested_related(logo_name=None)
    _first_stored_as(db_conn, _eml.NESTED_LOGO_BYTES, "text/plain")
    with monkeypatch.context() as m:
        m.setattr("localmail.parser.nested_related_parts", lambda msg, body: [])
        ids = _store(db_conn, tmp_path, {"m": raw})
    backfill_nested(db_conn, root=tmp_path, dry_run=False)
    after_nested = _stored(db_conn, ids)["m"]
    assert after_nested == write_attachments(db_conn, parse_message(raw), root=tmp_path)
    db_conn.rollback()
    assert [is_embedded(e) for e in after_nested] == [True]

    result = backfill_embedded(db_conn, dry_run=dry_run)
    assert (result.changed, result.only_embedded) == (0, 1)
    assert _stored(db_conn, ids)["m"] == after_nested


#: Every shape the type could matter for and several it cannot.
_MAILS: dict[str, bytes] = {
    "nameless_image": _nameless_shown(_PNG, b"one"),
    "nameless_octets": _nameless_shown(_OCTETS, b"two"),
    "named_logo": _eml.html_related_logo_only(),
    "mixed_parts": _eml.html_with_mixed_parts(),
    "nested": _eml.html_nested_related(),
    "pdf": _eml.with_attachment(),
    "plain": _eml.plain(),
}


@pytest.fixture
def archive(db_conn, tmp_path) -> dict[str, int]:
    """``_MAILS`` as a release before #365 stored them, with every blob row
    the two nameless parts name carrying another mail's type."""
    _first_stored_as(db_conn, b"one", "text/plain")
    _first_stored_as(db_conn, b"two", "image/png")
    ids = _store(db_conn, tmp_path, _MAILS)
    _strip_marks(db_conn)
    return ids


def _as_the_writer_stores_it(conn, root: Path) -> dict[str, object]:
    out: dict[str, object] = {
        name: write_attachments(conn, parse_message(raw), root=root)
        for name, raw in _MAILS.items()
    }
    conn.rollback()
    return out


def test_every_message_ends_up_as_the_writer_stores_it(
    db_conn, archive, tmp_path,
) -> None:
    backfill_embedded(db_conn, dry_run=False)
    assert _stored(db_conn, archive) == _as_the_writer_stores_it(db_conn, tmp_path)


def test_only_a_mail_whose_mark_rests_on_a_type_is_re_read(
    db_conn, archive, monkeypatch,
) -> None:
    """Reading every raw mail took the nested backfill 2½ minutes on the DGX;
    there 369 of 8,498 messages with stored parts need it."""
    real, read = embedded_backfill.parse_attachments, []

    def _spy(raw: bytes):
        read.append(raw)
        return real(raw)

    monkeypatch.setattr(embedded_backfill, "parse_attachments", _spy)
    backfill_embedded(db_conn, dry_run=True)
    assert read == [_MAILS["nameless_image"], _MAILS["nameless_octets"]]


def test_re_reading_every_mail_would_give_the_same_answer(
    db_conn, archive, monkeypatch,
) -> None:
    """Skipping the re-read is only a saving."""
    selective = backfill_embedded(db_conn, dry_run=False)
    stored = _stored(db_conn, archive)
    _strip_marks(db_conn)

    real, read = embedded_backfill.parse_attachments, []

    def _spy(raw: bytes):
        read.append(raw)
        return real(raw)

    monkeypatch.setattr(embedded_backfill, "parse_attachments", _spy)
    monkeypatch.setattr(embedded_backfill, "rests_on_type",
                        lambda entries, shown, *, blobs: True)
    assert backfill_embedded(db_conn, dry_run=False) == selective
    assert _stored(db_conn, archive) == stored
    assert len(read) == selective.scanned, "the control must really re-read"


def test_an_entry_the_mail_does_not_hold_is_judged_by_its_blob_row(
    db_conn, archive, monkeypatch,
) -> None:
    """A stored entry a re-parse does not reproduce (another interpreter, an
    older parser) still has a blob row, and that is all there is to go by."""
    monkeypatch.setattr(embedded_backfill, "parse_attachments", lambda raw: [])
    backfill_embedded(db_conn, dry_run=False)
    stored = _stored(db_conn, archive)
    flags = {name: [is_embedded(e) for e in stored[name]]
             for name in ("nameless_image", "nameless_octets")}
    # By the rows: text/plain for the image, image/png for the octets.
    assert flags == {"nameless_image": [False], "nameless_octets": [True]}


def _fail_on(monkeypatch, raw_to_fail: bytes) -> None:
    real = embedded_backfill.parse_attachments

    def _parse(raw: bytes):
        if raw == raw_to_fail:
            raise IndexError("list index out of range")
        return real(raw)

    monkeypatch.setattr(embedded_backfill, "parse_attachments", _parse)


def test_a_mail_that_no_longer_parses_is_left_as_it_was(
    db_conn, archive, tmp_path, monkeypatch, caplog,
) -> None:
    """Its own types cannot be read, and the blob row's is the wrong one to
    fall back on: that is #487. Unmarked, it goes on counting."""
    before = _stored(db_conn, archive)
    _fail_on(monkeypatch, _MAILS["nameless_image"])
    with caplog.at_level(logging.WARNING, logger="localmail.embedded_backfill"):
        result = backfill_embedded(db_conn, dry_run=False)
    assert result.unparsable == 1
    after = _stored(db_conn, archive)
    assert after["nameless_image"] == before["nameless_image"]
    expected = _as_the_writer_stores_it(db_conn, tmp_path)
    assert {k: v for k, v in after.items() if k != "nameless_image"} == {
        k: v for k, v in expected.items() if k != "nameless_image"}
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1
    assert f"message {archive['nameless_image']} " in warnings[0]
    assert "IndexError" in warnings[0]


def test_a_marked_mail_that_no_longer_parses_keeps_its_mark(
    db_conn, archive, monkeypatch,
) -> None:
    backfill_embedded(db_conn, dry_run=False)
    marked = _stored(db_conn, archive)["nameless_image"]
    _fail_on(monkeypatch, _MAILS["nameless_image"])
    result = backfill_embedded(db_conn, dry_run=False)
    assert (result.changed, result.unparsable) == (0, 1)
    assert _stored(db_conn, archive)["nameless_image"] == marked
    # Counted as it is stored: still a message with nothing but an image.
    assert result.only_embedded == 3


def test_the_command_reports_a_mail_it_could_not_read(
    db_dsn, archive, tmp_path, monkeypatch,
) -> None:
    _fail_on(monkeypatch, _MAILS["nameless_image"])
    config = tmp_path / "config.toml"
    config.write_text(f'[database]\ndsn = "{db_dsn}"\n'
                      f'[attachments]\nroot = "{tmp_path}"\n')
    result = CliRunner().invoke(
        main, ["--config", str(config), "backfill-embedded-attachments"])
    assert result.exit_code == 0, result.output
    assert ("messages that could not be parsed, left as they were: 1 "
            "(see the log)") in result.stdout


def test_with_own_types_describes_only_the_blobs_that_have_a_row() -> None:
    rows = {"aa": Blob(4, "text/plain"), "bb": Blob(9, "image/png")}
    own = {"aa": Blob(4, "image/png"), "cc": Blob(7, "image/gif")}
    assert with_own_types(rows, own) == {
        "aa": Blob(4, "image/png"), "bb": Blob(9, "image/png")}
    assert rows["aa"] == Blob(4, "text/plain"), "the batch's map is shared"


def test_re_reading_a_mail_does_not_measure_a_part_without_a_blob_row(
    db_conn, tmp_path,
) -> None:
    """A shown image whose blob row is gone is of unknown size, so it counts
    (``embedded_images``). That must not depend on whether a *sibling* part
    made the backfill re-read the mail, which does know the size."""
    raw = _eml.html_nested_related(logo_name=None, second_logo=True)
    ids = _store(db_conn, tmp_path, {"m": raw})
    assert [is_embedded(e) for e in _stored(db_conn, ids)["m"]] == [True, True]
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM attachment_blobs WHERE sha256 = %s",
                    (hashlib.sha256(b"second-logo").digest(),))
    db_conn.commit()
    backfill_embedded(db_conn, dry_run=False)
    stored = _stored(db_conn, ids)["m"]
    assert [(e["filename"], is_embedded(e)) for e in stored] == [
        ("attachment", True), ("second.png", False)]
