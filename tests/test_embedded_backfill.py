# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""``localmail backfill-embedded-attachments`` (#365)."""
from __future__ import annotations

from dataclasses import replace

import psycopg
import pytest
from click.testing import CliRunner
from psycopg.types.json import Jsonb

from localmail import embedded_backfill, sync
from localmail.api.sanitize import MAX_EMBED_SCAN_CHARS
from localmail.cli import main
from localmail.embedded_backfill import EmbeddedBackfill, backfill_embedded
from localmail.embedded_images import MAX_EMBEDDED_IMAGE_BYTES
from localmail.search.attachment_presence import HAS_ATTACHMENT_SQL

from . import _eml

_SHA = "ab" * 32
_LOGO = {"filename": "logo.png", "sha256": _SHA, "content_id": "logo@x"}
#: Shown in the body like the logo, but photo-sized.
_PHOTO = {"filename": "IMG_1.jpg", "sha256": "cd" * 32, "content_id": "logo@x"}
#: Shown, and no blob row says how large it is.
_UNMEASURED = {"filename": "gone.png", "sha256": "ef" * 32, "content_id": "logo@x"}
_BAD_HASH = {"filename": "odd.png", "sha256": "not hex", "content_id": "logo@x"}
_PDF = {"filename": "report.pdf", "sha256": _SHA, "content_id": "pdf@x"}
#: Shown through an <img>, but a document.
_SHOWN_PDF = {"filename": "deed.pdf", "sha256": "0f" * 32, "content_id": "logo@x"}
_HTML = '<img src="cid:logo@x">'

#: key -> (attachments, body_html)
_SHAPES: dict[str, tuple[object, str | None]] = {
    "logo_only": ([_LOGO], _HTML),
    "logo_and_pdf": ([_LOGO, _PDF], _HTML),
    "pdf_only": ([_PDF], _HTML),
    "no_html": ([_LOGO], None),
    "none": ([], _HTML),
    "not_an_array": ({}, _HTML),
    "odd_entry": (["text", _LOGO], _HTML),
    "photo": ([_PHOTO], _HTML),
    "unmeasured": ([_UNMEASURED, _BAD_HASH], _HTML),
    "shown_pdf": ([_SHOWN_PDF], _HTML),
    "stale_mark": ([{**_PHOTO, "embedded": True}], _HTML),
    "upper_case_hash": ([{**_LOGO, "sha256": _SHA.upper()}], _HTML),
    "too_large": ([_LOGO], _HTML + " " * MAX_EMBED_SCAN_CHARS),
}


@pytest.fixture
def seeded(db_conn: psycopg.Connection) -> dict[str, int]:
    ids: dict[str, int] = {}
    with db_conn.cursor() as cur:
        cur.execute("INSERT INTO accounts (name, email_address, imap_host, auth_method)"
                    " VALUES ('a', 'a@x', 'h', 'password') RETURNING id")
        row = cur.fetchone()
        assert row is not None
        for sha, mime, size in (
            (_SHA, "image/png", 5_000),
            ("cd" * 32, "image/jpeg", MAX_EMBEDDED_IMAGE_BYTES + 1),
            ("0f" * 32, "application/pdf", 5_000),
        ):
            cur.execute("INSERT INTO attachment_blobs (sha256, path, mime_type,"
                        " size_bytes) VALUES (%s, %s, %s, %s)",
                        (bytes.fromhex(sha), f"/nonexistent/{sha}", mime, size))
        for i, (key, (attachments, html)) in enumerate(_SHAPES.items()):
            cur.execute(
                "INSERT INTO messages (account_id, message_id, raw_sha256, body_html,"
                " headers, raw_bytes, size_bytes, attachments)"
                " VALUES (%s, %s, %s, %s, '{}'::jsonb, 'r', 1, %s) RETURNING id",
                (row[0], f"<{key}>", bytes([i + 1]) * 32, html, Jsonb(attachments)),
            )
            got = cur.fetchone()
            assert got is not None
            ids[key] = got[0]
    db_conn.commit()
    return ids


def _stored(conn: psycopg.Connection, ids: dict[str, int]) -> dict[str, object]:
    with conn.cursor() as cur:
        cur.execute("SELECT id, attachments FROM messages")
        by_id = dict(cur.fetchall())
    conn.rollback()
    return {key: by_id[mid] for key, mid in ids.items()}


_MARKED = {**_LOGO, "embedded": True}
_EXPECTED: dict[str, object] = {
    **{key: shape[0] for key, shape in _SHAPES.items()},
    "logo_only": [_MARKED],
    "logo_and_pdf": [_MARKED, _PDF],
    "odd_entry": ["text", _MARKED],
    "stale_mark": [_PHOTO],
    "upper_case_hash": [{**_MARKED, "sha256": _SHA.upper()}],
}
#: scanned: every non-empty array. only_embedded: ``logo_only`` and
#: ``upper_case_hash``.
#: undecided: ``shown_pdf``, whose mark a type would decide and whose stored
#: mail (``'r'``) holds no part at all.
_RESULT = EmbeddedBackfill(scanned=11, changed=5, only_embedded=2, too_large=1,
                           undecided=1)


@pytest.mark.parametrize("batch_rows", [1, 2, 100])
def test_it_marks_exactly_the_embedded_images(
    db_conn, seeded, monkeypatch, batch_rows,
) -> None:
    monkeypatch.setattr(embedded_backfill, "BATCH_ROWS", batch_rows)
    assert backfill_embedded(db_conn, dry_run=False) == _RESULT
    assert _stored(db_conn, seeded) == _EXPECTED


def test_a_second_run_changes_nothing(db_conn, seeded) -> None:
    backfill_embedded(db_conn, dry_run=False)
    again = backfill_embedded(db_conn, dry_run=False)
    assert again == replace(_RESULT, changed=0)


def test_a_dry_run_reports_the_same_and_writes_nothing(db_conn, seeded) -> None:
    before = _stored(db_conn, seeded)
    assert backfill_embedded(db_conn, dry_run=True) == _RESULT
    assert _stored(db_conn, seeded) == before


def test_an_interrupted_run_keeps_the_finished_batches(
    db_conn, seeded, monkeypatch,
) -> None:
    monkeypatch.setattr(embedded_backfill, "BATCH_ROWS", 1)
    real, calls = embedded_backfill.mark_shown, []

    def _fail_on_second(entries, shown, *, blobs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("killed")
        return real(entries, shown, blobs=blobs)

    monkeypatch.setattr(embedded_backfill, "mark_shown", _fail_on_second)
    with pytest.raises(RuntimeError):
        backfill_embedded(db_conn, dry_run=False)
    db_conn.rollback()
    stored = _stored(db_conn, seeded)
    assert stored["logo_only"] == [_MARKED]
    assert stored["logo_and_pdf"] == [_LOGO, _PDF]


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_real_run_holds_the_rows_it_is_rewriting(
    db_conn, db_dsn, seeded, monkeypatch, dry_run,
) -> None:
    """It reads ``attachments``, then writes the whole column back, and so
    does ``backfill-nested-attachments`` (#484). Run at the same time, either
    could overwrite the other's change unless the read holds the row. A dry
    run writes nothing and must not hold up anything."""
    real, outcomes = embedded_backfill.mark_shown, []

    def _probe(entries, shown, *, blobs):
        if not outcomes:
            with psycopg.connect(db_dsn) as other:
                try:
                    other.execute("SELECT 1 FROM messages WHERE id = %s"
                                  " FOR NO KEY UPDATE NOWAIT", (seeded["logo_only"],))
                    outcomes.append("free")
                except psycopg.errors.LockNotAvailable:
                    outcomes.append("held")
                other.rollback()
        return real(entries, shown, blobs=blobs)

    monkeypatch.setattr(embedded_backfill, "mark_shown", _probe)
    backfill_embedded(db_conn, dry_run=dry_run)
    assert outcomes == ["free" if dry_run else "held"]


@pytest.mark.parametrize("flags, verb", [([], "updated"), (["--dry-run"], "would update")])
def test_the_command_reports_what_it_did(
    db_conn, db_dsn, seeded, tmp_path, flags, verb,
) -> None:
    result = _run_command(db_dsn, tmp_path, *flags)
    assert result.exit_code == 0, result.output
    assert f"{verb} the embedded-image mark on 5 of 11 messages" in result.stdout
    assert "2 have no other attachment" in result.stdout
    assert "1 left as attachments: HTML body too large to check" in result.stdout
    assert (_stored(db_conn, seeded) == _EXPECTED) is (not flags)


def _run_command(db_dsn, tmp_path, *flags):
    config = tmp_path / "config.toml"
    config.write_text(f'[database]\ndsn = "{db_dsn}"\n'
                      f'[attachments]\nroot = "{tmp_path}"\n')
    return CliRunner().invoke(
        main, ["--config", str(config), "backfill-embedded-attachments", *flags])


def test_the_command_names_the_remedy_on_contention(
    db_dsn, seeded, tmp_path, monkeypatch,
) -> None:
    def _contended(*args, **kwargs):
        raise psycopg.errors.DeadlockDetected("deadlock detected")

    monkeypatch.setattr(embedded_backfill, "backfill_embedded", _contended)
    result = _run_command(db_dsn, tmp_path)
    assert result.exit_code == 1
    assert "DeadlockDetected" in result.stderr
    assert "finished batches are kept; re-run" in result.stderr


def test_a_synced_message_is_marked_and_the_backfill_agrees(
    db_conn, tmp_path,
) -> None:
    """From raw mail to the filter. Sync, import and retry-failed all store
    through ``process_one_message``."""
    with db_conn.cursor() as cur:
        cur.execute("INSERT INTO accounts (name, email_address, imap_host, auth_method)"
                    " VALUES ('a', 'a@x', 'h', 'password') RETURNING id")
        acct = cur.fetchone()[0]
        cur.execute("INSERT INTO mailboxes (account_id, name) VALUES (%s, 'INBOX')"
                    " RETURNING id", (acct,))
        mailbox = cur.fetchone()[0]
    ids = [
        sync.process_one_message(
            db_conn, account_id=acct, mailbox_id=mailbox, uid=uid, raw=raw,
            flags=[], attachments_root=tmp_path)[0]
        for uid, raw in enumerate(
            (_eml.html_related_logo_only(), _eml.html_with_mixed_parts()), start=1)
    ]
    db_conn.commit()
    with db_conn.cursor() as cur:
        cur.execute(f"SELECT m.id, {HAS_ATTACHMENT_SQL} FROM messages m")
        assert dict(cur.fetchall()) == {ids[0]: False, ids[1]: True}
    assert backfill_embedded(db_conn, dry_run=False) == EmbeddedBackfill(
        scanned=2, changed=0, only_embedded=1, too_large=0, undecided=0)
