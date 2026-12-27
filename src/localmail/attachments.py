# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Content-addressable attachment storage.

Each attachment payload is stored exactly once on disk, at
`<root>/blobs/<aa>/<bb>/<sha256_hex>`, and indexed by a row in the
`attachment_blobs` table keyed on the 32-byte sha256. A message's
`messages.attachments` JSONB column records, per attachment in that message:

    {"filename": "<original filename from this email>",
     "sha256": "<hex>",
     "content_id": "<cid-without-brackets>",  # omitted when None
     "embedded": true}                        # omitted when false

`content_id` is the message-local Content-Id header value with the angle
brackets stripped (e.g. "image1@example"). Downstream HTML rendering uses it
to rewrite `<img src="cid:…">` references to actual blob URLs so inline
images render. Any part may carry one, whatever its disposition: many PDFs
do. `embedded` marks an image the HTML body really shows, photo-sized ones
excepted (see `embedded_images`); such a part does not count as an attachment
in search.

The original `filename` is preserved per-message so files can be restored
with the names they had when received. The bytes are deduplicated across all
messages and accounts.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from pathlib import Path

import psycopg

from .blob_temps import new_temp_path
from .embedded_images import Blob, mark_embedded
from .parser import Attachment, ParsedMessage

_UNSAFE = re.compile(r"[/\\\x00-\x1f\x7f]")


def sanitize_filename(name: str) -> str:
    """Render a filename safe for an arbitrary FS without leaking path separators.

    Used only for the *recorded* filename in the JSONB column — the on-disk
    name is the sha256 hex and is never derived from this.
    """
    if not name or not name.strip():
        return "attachment"
    cleaned = _UNSAFE.sub("_", name)
    cleaned = cleaned.lstrip("._")
    if not cleaned:
        return "attachment"
    return cleaned


def blob_path(root: Path, sha256_hex: str) -> Path:
    """Return the on-disk path for a blob, two-level fan-out by hex prefix."""
    return Path(root) / "blobs" / sha256_hex[:2] / sha256_hex[2:4] / sha256_hex


def entry_for(att: Attachment) -> dict:
    """The `messages.attachments` entry for one part, before any `embedded`
    mark: `filename`, `sha256`, and `content_id` when the part has one.

    One rule for the writer and for `nested_backfill`, which must append to an
    old message exactly what the writer stores for a new one.
    """
    row: dict = {"filename": sanitize_filename(att.filename),
                 "sha256": hashlib.sha256(att.payload).hexdigest()}
    if att.content_id:
        row["content_id"] = att.content_id
    return row


def part_blobs(rows: Sequence[dict], parts: Sequence[Attachment]) -> dict[str, Blob]:
    """What the mail itself says about its parts' bytes: each payload's size
    and the part's own MIME type, by sha256 hex. `rows` are the parts'
    entries (`entry_for`), which carry the hash. Of several parts with the
    same bytes, the last.

    This, and not the `attachment_blobs` rows, is what `mark_embedded` is to
    be handed: a row keeps the type of whichever mail brought those bytes
    first (#487). One rule for the writer and both backfills.
    """
    return {row["sha256"]: Blob(len(att.payload), att.mime_type)
            for row, att in zip(rows, parts, strict=True)}


def store_blob(
    cur: psycopg.Cursor, att: Attachment, sha_hex: str, *, root: Path,
) -> None:
    """Write `att`'s bytes to the blob tree unless they are there, and insert
    its `attachment_blobs` row unless one exists (the first writer's MIME
    type stays). `sha_hex` is the payload's sha256, as `entry_for` gives it.
    """
    path = blob_path(root, sha_hex)

    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        # Unique temp name per writer: the daemon runs two threads per
        # account (IDLE + poll) and Gmail delivers the same message to
        # INBOX and other labels at once, so two threads can write the
        # same blob concurrently. A shared `<sha>.tmp` let one writer
        # truncate the temp the other was about to atomically `replace`
        # into place, installing a corrupted (short/zero) blob at the
        # canonical path. A uuid suffix keeps each writer's temp private;
        # both hold identical bytes, so whichever `replace` wins is
        # correct. content-addressed, so a redundant write is harmless.
        #
        # A hard kill (SIGKILL/OOM/power loss) between the write and the
        # replace strands the temp: unlike the old shared name, nothing
        # reuses or overwrites it. `blob_temps` owns the name *and* the
        # sweep that collects those (#237), so the two cannot drift.
        tmp = new_temp_path(path)
        try:
            tmp.write_bytes(att.payload)
            tmp.replace(path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    cur.execute(
        """
        INSERT INTO attachment_blobs (sha256, path, mime_type, size_bytes)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (sha256) DO NOTHING
        """,
        (bytes.fromhex(sha_hex), str(path.resolve()), att.mime_type,
         len(att.payload)),
    )


def write_attachments(
    conn: psycopg.Connection,
    parsed: ParsedMessage,
    *,
    root: Path,
) -> list[dict]:
    """Write any not-yet-stored attachment payloads to the blob tree and upsert
    `attachment_blobs` rows. Return the per-message entries ready for
    `messages.attachments` JSONB. Each entry has `filename` and `sha256`; a
    part with a Content-ID also carries `content_id` (sans angle brackets) so
    HTML body `cid:` references can be rewritten on render, and an
    embedded image carries `embedded: true`.

    The caller owns the surrounding transaction; this function does not commit.
    """
    if not parsed.attachments:
        return []

    rows = [entry_for(att) for att in parsed.attachments]
    with conn.cursor() as cur:
        for row, att in zip(rows, parsed.attachments, strict=True):
            store_blob(cur, att, row["sha256"], root=root)

    return mark_embedded(rows, parsed.body_html,
                         blobs=part_blobs(rows, parsed.attachments))
