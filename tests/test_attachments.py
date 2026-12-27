# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

import hashlib
from email.message import EmailMessage
from pathlib import Path

import pytest

from localmail.attachments import (
    blob_path,
    entry_for,
    part_blobs,
    sanitize_filename,
    write_attachments,
)
from localmail.embedded_images import Blob
from localmail.parser import Attachment, parse_message

from . import _eml


def test_blob_path_uses_two_level_hex_fanout(tmp_path: Path):
    p = blob_path(tmp_path, "3fa2c8" + "0" * 58)
    assert p.relative_to(tmp_path).parts == ("blobs", "3f", "a2", "3fa2c8" + "0" * 58)


def test_write_one_attachment_writes_blob_and_inserts_row(db_conn, tmp_path: Path):
    parsed = parse_message(_eml.with_attachment())
    rows = write_attachments(db_conn, parsed, root=tmp_path)
    db_conn.commit()

    assert len(rows) == 1
    row = rows[0]
    assert row["filename"] == "pixel.png"
    assert isinstance(row["sha256"], str) and len(row["sha256"]) == 64

    digest = bytes.fromhex(row["sha256"])
    assert digest == hashlib.sha256(parsed.attachments[0].payload).digest()

    on_disk = blob_path(tmp_path, row["sha256"])
    assert on_disk.exists()
    assert on_disk.read_bytes() == parsed.attachments[0].payload

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT path, mime_type, size_bytes FROM attachment_blobs WHERE sha256=%s",
            (digest,),
        )
        path, mime, size = cur.fetchone()
        assert Path(path) == on_disk.resolve()
        assert mime == "image/png"
        assert size == len(parsed.attachments[0].payload)


def test_same_blob_from_two_messages_writes_file_and_row_only_once(
    db_conn, tmp_path: Path
):
    parsed = parse_message(_eml.with_attachment())

    write_attachments(db_conn, parsed, root=tmp_path)
    rows = write_attachments(db_conn, parsed, root=tmp_path)
    db_conn.commit()

    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM attachment_blobs")
        assert cur.fetchone()[0] == 1

    # Both calls return the same shape so the message's attachments JSONB is the
    # same regardless of who saw the bytes first.
    assert rows[0]["sha256"] == hashlib.sha256(parsed.attachments[0].payload).digest().hex()


def test_two_attachments_same_name_different_bytes_create_two_blobs(
    db_conn, tmp_path: Path
):
    parsed = parse_message(_eml.two_attachments_same_name())
    rows = write_attachments(db_conn, parsed, root=tmp_path)
    db_conn.commit()

    assert len(rows) == 2
    assert rows[0]["filename"] == "note.txt"
    assert rows[1]["filename"] == "note.txt"
    assert rows[0]["sha256"] != rows[1]["sha256"]  # different bytes -> different blobs

    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM attachment_blobs")
        assert cur.fetchone()[0] == 2


def test_original_filename_preserved_per_message(db_conn, tmp_path: Path):
    payload = b"identical bytes across two emails"
    parsed_a = parse_message(_eml.plain())
    parsed_a.attachments = [Attachment(filename="invoice-Q1.pdf", mime_type="application/pdf", payload=payload)]
    parsed_b = parse_message(_eml.multipart_alt())
    parsed_b.attachments = [Attachment(filename="Invoice 2024.pdf", mime_type="application/pdf", payload=payload)]

    rows_a = write_attachments(db_conn, parsed_a, root=tmp_path)
    rows_b = write_attachments(db_conn, parsed_b, root=tmp_path)
    db_conn.commit()

    # One shared blob.
    assert rows_a[0]["sha256"] == rows_b[0]["sha256"]
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM attachment_blobs")
        assert cur.fetchone()[0] == 1

    # But each message's JSONB keeps its own filename — that's what allows
    # restoring with the original names.
    assert rows_a[0]["filename"] == "invoice-Q1.pdf"
    assert rows_b[0]["filename"] == "Invoice 2024.pdf"


def test_no_attachments_returns_empty_list_and_writes_nothing(db_conn, tmp_path: Path):
    parsed = parse_message(_eml.plain())
    rows = write_attachments(db_conn, parsed, root=tmp_path)
    db_conn.commit()

    assert rows == []
    assert not (tmp_path / "blobs").exists()
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM attachment_blobs")
        assert cur.fetchone()[0] == 0


def test_sanitize_filename_strips_path_separators_and_control_chars():
    assert sanitize_filename("../etc/passwd") == "etc_passwd"
    assert sanitize_filename("a/b\\c") == "a_b_c"
    assert sanitize_filename("foo\x00bar") == "foo_bar"
    assert sanitize_filename(".hidden") == "hidden"
    assert sanitize_filename("") == "attachment"
    assert sanitize_filename("   ") == "attachment"


def test_write_attachments_includes_content_id_for_inline_image(db_conn, tmp_path: Path):
    """Inline images must carry `content_id` in the JSONB row so the HTML
    body sanitiser can rewrite cid: references."""
    parsed = parse_message(_eml.html_with_inline_image())
    rows = write_attachments(db_conn, parsed, root=tmp_path)
    db_conn.commit()

    assert len(rows) == 1
    assert rows[0]["filename"] == "inline.png"
    assert rows[0]["content_id"] == "inline-pixel@example"
    assert "sha256" in rows[0]


def test_write_attachments_omits_content_id_for_regular_attachment(
    db_conn, tmp_path: Path
):
    parsed = parse_message(_eml.with_attachment())
    rows = write_attachments(db_conn, parsed, root=tmp_path)
    db_conn.commit()

    assert len(rows) == 1
    assert "content_id" not in rows[0]


def test_write_attachments_marks_only_images_the_body_shows(db_conn, tmp_path: Path):
    """#365: by the body's reference, not by Content-Disposition or by having
    a Content-ID."""
    rows = write_attachments(
        db_conn, parse_message(_eml.html_with_mixed_parts()), root=tmp_path)
    db_conn.commit()
    assert {r["filename"]: r.get("embedded") for r in rows} == {
        "logo.png": True, "paper.png": None, "report.pdf": None}
    assert all("embedded" in r for r in rows if r["filename"] == "logo.png")


def test_write_attachments_leaves_a_shown_photo_unmarked(
    db_conn, tmp_path: Path, monkeypatch,
):
    """Judged by the decoded payload's length."""
    parsed = parse_message(_eml.html_with_mixed_parts())
    logo = next(a for a in parsed.attachments if a.filename == "logo.png")
    monkeypatch.setattr(
        "localmail.embedded_images.MAX_EMBEDDED_IMAGE_BYTES", len(logo.payload))
    assert write_attachments(db_conn, parsed, root=tmp_path)[0].get("embedded") is True
    logo.payload += b"x"
    assert "embedded" not in write_attachments(db_conn, parsed, root=tmp_path)[0]
    db_conn.commit()


def test_write_attachments_marks_a_logo_whose_bytes_are_already_stored(
    db_conn, tmp_path: Path,
):
    """A signature logo arrives with every mail of its sender."""
    parsed = parse_message(_eml.html_with_mixed_parts())
    first = write_attachments(db_conn, parsed, root=tmp_path)
    assert write_attachments(db_conn, parsed, root=tmp_path) == first
    assert first[0].get("embedded") is True
    db_conn.commit()


def test_write_attachments_stores_a_nested_logo_and_marks_it(
    db_conn, tmp_path: Path,
):
    """#484: the image beside the HTML in a nested ``multipart/related`` is
    stored after the real attachment, and is not one itself (#365)."""
    rows = write_attachments(
        db_conn, parse_message(_eml.html_nested_related(with_pdf=True)), root=tmp_path)
    db_conn.commit()
    assert [(r["filename"], r.get("content_id"), r.get("embedded")) for r in rows] == [
        ("invoice.pdf", None, None), ("logo.png", "logo@x", True)]
    assert blob_path(tmp_path, rows[1]["sha256"]).read_bytes() == _eml.NESTED_LOGO_BYTES


def test_part_blobs_is_each_part_s_own_size_and_type_by_hash():
    """What the mail itself says about its parts' bytes, as opposed to the
    `attachment_blobs` row, which keeps the first writer's type (#487)."""
    parts = [
        Attachment(filename="a", mime_type="image/png", payload=b"logo"),
        Attachment(filename="b", mime_type="application/pdf", payload=b"%PDF"),
    ]
    rows = [entry_for(p) for p in parts]
    assert part_blobs(rows, parts) == {
        rows[0]["sha256"]: Blob(4, "image/png"),
        rows[1]["sha256"]: Blob(4, "application/pdf"),
    }


def test_part_blobs_keeps_the_last_of_two_parts_with_the_same_bytes():
    """As the writer always did: one map entry per payload."""
    parts = [
        Attachment(filename="a", mime_type="text/plain", payload=b"same"),
        Attachment(filename="b", mime_type="image/png", payload=b"same"),
    ]
    rows = [entry_for(p) for p in parts]
    assert part_blobs(rows, parts) == {rows[0]["sha256"]: Blob(4, "image/png")}


def test_part_blobs_refuses_rows_that_are_not_these_parts():
    parts = [Attachment(filename="a", mime_type="text/plain", payload=b"x")]
    with pytest.raises(ValueError):
        part_blobs([], parts)


@pytest.mark.parametrize("image_first, marks", [
    (True, [False, False]),
    (False, [True, False]),
])
def test_write_attachments_judges_same_bytes_by_the_last_part_s_type(
    db_conn, tmp_path: Path, image_first: bool, marks: list[bool],
):
    """One mail carrying the same bytes under two types: one map entry per
    payload, the last part's (`part_blobs`). Both backfills use that map too,
    so a message is marked the same whichever of the three writes it."""
    kinds = [("image", "png"), ("application", "octet-stream")]
    if not image_first:
        kinds.reverse()
    msg = EmailMessage()
    msg["Message-Id"] = "<same-bytes@example.com>"
    msg.set_content('<img src="cid:logo@x">', subtype="html")
    msg.add_related(b"same", maintype=kinds[0][0], subtype=kinds[0][1], cid="<logo@x>")
    msg.add_related(b"same", maintype=kinds[1][0], subtype=kinds[1][1])
    rows = write_attachments(db_conn, parse_message(msg.as_bytes()), root=tmp_path)
    assert [r.get("embedded") is True for r in rows] == marks
