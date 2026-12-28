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


def _nameless_shown(kind: tuple[str, str], payload: bytes, tag: str = "") -> bytes:
    """``related[html, <part>]``: the body shows the part, which has a type
    and a Content-ID but no file name, as most inline images do. ``tag``
    tells two mails with the same payload apart."""
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Nameless"
    msg["Message-Id"] = f"<nameless-{payload.decode()}{tag}@example.com>"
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
    resting = embedded_backfill.parts_resting_on_type
    monkeypatch.setattr(
        embedded_backfill, "parts_resting_on_type",
        lambda entries, shown, *, blobs: _AlwaysReRead(
            resting(entries, shown, blobs=blobs)))
    assert backfill_embedded(db_conn, dry_run=False) == selective
    assert _stored(db_conn, archive) == stored
    assert len(read) == selective.scanned, "the control must really re-read"


class _AlwaysReRead(frozenset):
    """The real answer, but truthy even when empty."""

    def __bool__(self) -> bool:
        return True


def _fail_on(monkeypatch, raw_to_fail: bytes) -> None:
    real = embedded_backfill.parse_attachments

    def _parse(raw: bytes):
        if raw == raw_to_fail:
            raise IndexError("list index out of range")
        return real(raw)

    monkeypatch.setattr(embedded_backfill, "parse_attachments", _parse)


#: What the rows say of the two nameless parts is the opposite of the truth,
#: so "left as stored" and "judged by the row" differ for each, before the
#: marks are set and after.
_NAMELESS = ("nameless_image", "nameless_octets")


@pytest.mark.parametrize("name", _NAMELESS)
@pytest.mark.parametrize("marked_first", [False, True])
def test_a_mail_that_no_longer_parses_is_left_as_it_was(
    db_conn, archive, tmp_path, monkeypatch, caplog, name, marked_first,
) -> None:
    """Its parts' own types cannot be read, and the blob row's is the wrong
    one to fall back on: that is #487."""
    if marked_first:
        backfill_embedded(db_conn, dry_run=False)
    before = _stored(db_conn, archive)
    _fail_on(monkeypatch, _MAILS[name])
    with caplog.at_level(logging.WARNING, logger="localmail.embedded_backfill"):
        result = backfill_embedded(db_conn, dry_run=False)
    assert result.undecided == 1
    after = _stored(db_conn, archive)
    assert after[name] == before[name]
    expected = _as_the_writer_stores_it(db_conn, tmp_path)
    assert {k: v for k, v in after.items() if k != name} == {
        k: v for k, v in expected.items() if k != name}
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1
    assert f"message {archive[name]} " in warnings[0]
    assert "IndexError" in warnings[0]
    # Counted as it is stored.
    with_only_images = 2 + (marked_first or name != "nameless_image")
    assert result.only_embedded == with_only_images


def test_a_part_the_stored_mail_does_not_hold_leaves_the_message_as_it_was(
    db_conn, archive, monkeypatch, caplog,
) -> None:
    """A stored entry a re-parse does not reproduce (another interpreter, an
    older parser). Its own type cannot be read either, so the same rule: the
    row's type is not trusted where a type decides."""
    backfill_embedded(db_conn, dry_run=False)
    before = _stored(db_conn, archive)
    assert [[is_embedded(e) for e in before[n]] for n in _NAMELESS] == [[True], [False]]

    monkeypatch.setattr(embedded_backfill, "parse_attachments", lambda raw: [])
    with caplog.at_level(logging.WARNING, logger="localmail.embedded_backfill"):
        result = backfill_embedded(db_conn, dry_run=False)
    assert (result.changed, result.undecided) == (0, 2)
    assert _stored(db_conn, archive) == before
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 2
    assert all("does not hold" in w for w in warnings)
    assert warnings[0].startswith(f"message {archive['nameless_image']}:")


def test_two_messages_with_the_same_bytes_are_each_judged_by_their_own_mail(
    db_conn, tmp_path,
) -> None:
    """One batch, one blob row, two mails that call the bytes different
    things.

    This does not pin the batch's row map against being written to: a row's
    *type* never decides a mark (a part whose type decides is read from its
    own mail, or the message is left alone), so such a leak changes no
    result. Mutation-checked: it survives, as an equivalent mutant."""
    first = _nameless_shown(_PNG, b"same", tag="-a")
    second = _nameless_shown(_OCTETS, b"same", tag="-b")
    _first_stored_as(db_conn, b"same", "text/plain")
    ids = _store(db_conn, tmp_path, {"first": first, "second": second})
    backfill_embedded(db_conn, dry_run=False)
    stored = _stored(db_conn, ids)
    assert [[is_embedded(e) for e in stored[n]] for n in ("first", "second")] == [
        [True], [False]]
    # Read the other way round, too: the second mail's type would unmark the
    # first on the next run.
    assert backfill_embedded(db_conn, dry_run=False).changed == 0


def test_a_message_deleted_under_a_dry_run_is_passed_over(
    db_conn, db_dsn, archive, monkeypatch,
) -> None:
    """A dry run holds no row, so a message can go between the batch read and
    the read of its raw mail. A real run holds it (see the lock test)."""
    real = embedded_backfill.raw_mail
    doomed = archive["nameless_image"]

    def _deleted_first(cur, message_id):
        if message_id == doomed:
            with psycopg.connect(db_dsn) as other:
                other.execute("DELETE FROM messages WHERE id = %s", (doomed,))
        return real(cur, message_id)

    whole = backfill_embedded(db_conn, dry_run=True)
    monkeypatch.setattr(embedded_backfill, "raw_mail", _deleted_first)
    result = backfill_embedded(db_conn, dry_run=True)
    assert (result.changed, result.undecided) == (whole.changed - 1, 0)
    assert result.only_embedded == whole.only_embedded - 1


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
    assert ("messages left as they were, a part's own type could not be "
            "read: 1 (see the log)") in result.stdout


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
