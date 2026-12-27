# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""``localmail backfill-embedded-attachments`` (#365)."""
from __future__ import annotations

import psycopg
import pytest
from click.testing import CliRunner
from psycopg.types.json import Jsonb

from localmail import embedded_backfill
from localmail.cli import main
from localmail.embedded_backfill import EmbeddedBackfill, backfill_embedded
from localmail.embedded_images import MAX_EMBEDDED_IMAGE_BYTES

_SHA = "ab" * 32
_LOGO = {"filename": "logo.png", "sha256": _SHA, "content_id": "logo@x"}
#: Shown in the body like the logo, but photo-sized.
_PHOTO = {"filename": "IMG_1.jpg", "sha256": "cd" * 32, "content_id": "logo@x"}
#: Shown, and no blob row says how large it is.
_UNMEASURED = {"filename": "gone.png", "sha256": "ef" * 32, "content_id": "logo@x"}
_BAD_HASH = {"filename": "odd.png", "sha256": "not hex", "content_id": "logo@x"}
_PDF = {"filename": "report.pdf", "sha256": _SHA, "content_id": "pdf@x"}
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
}


@pytest.fixture
def seeded(db_conn: psycopg.Connection) -> dict[str, int]:
    ids: dict[str, int] = {}
    with db_conn.cursor() as cur:
        cur.execute("INSERT INTO accounts (name, email_address, imap_host, auth_method)"
                    " VALUES ('a', 'a@x', 'h', 'password') RETURNING id")
        row = cur.fetchone()
        assert row is not None
        for sha, size in ((_SHA, 5_000), ("cd" * 32, MAX_EMBEDDED_IMAGE_BYTES + 1)):
            cur.execute("INSERT INTO attachment_blobs (sha256, path, mime_type,"
                        " size_bytes) VALUES (%s, %s, 'image/png', %s)",
                        (bytes.fromhex(sha), f"/nonexistent/{sha}", size))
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
}
#: scanned: every non-empty array. only_embedded: just ``logo_only``.
_RESULT = EmbeddedBackfill(scanned=7, changed=3, only_embedded=1)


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
    assert again == EmbeddedBackfill(scanned=7, changed=0, only_embedded=1)


def test_a_dry_run_reports_the_same_and_writes_nothing(db_conn, seeded) -> None:
    before = _stored(db_conn, seeded)
    assert backfill_embedded(db_conn, dry_run=True) == _RESULT
    assert _stored(db_conn, seeded) == before


def test_an_interrupted_run_keeps_the_finished_batches(
    db_conn, seeded, monkeypatch,
) -> None:
    monkeypatch.setattr(embedded_backfill, "BATCH_ROWS", 1)
    real, calls = embedded_backfill.mark_embedded, []

    def _fail_on_second(entries, html, *, sizes):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("killed")
        return real(entries, html, sizes=sizes)

    monkeypatch.setattr(embedded_backfill, "mark_embedded", _fail_on_second)
    with pytest.raises(RuntimeError):
        backfill_embedded(db_conn, dry_run=False)
    db_conn.rollback()
    stored = _stored(db_conn, seeded)
    assert stored["logo_only"] == [_MARKED]
    assert stored["logo_and_pdf"] == [_LOGO, _PDF]


@pytest.mark.parametrize("flags, verb", [([], "marked"), (["--dry-run"], "would mark")])
def test_the_command_reports_what_it_did(
    db_conn, db_dsn, seeded, tmp_path, flags, verb,
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f'[database]\ndsn = "{db_dsn}"\n'
                      f'[attachments]\nroot = "{tmp_path}"\n')
    result = CliRunner().invoke(
        main, ["--config", str(config), "backfill-embedded-attachments", *flags])
    assert result.exit_code == 0, result.output
    assert f"{verb} embedded images in 3 of 7 messages" in result.stdout
    assert "1 have no other attachment" in result.stdout
    assert (_stored(db_conn, seeded) == _EXPECTED) is (not flags)
