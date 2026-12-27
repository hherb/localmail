# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Mark embedded images on messages stored before #365.

The rule (``embedded_images.mark_embedded``) needs only the stored
``body_html``, ``attachments`` and blob rows, so nothing is re-parsed or
re-fetched. A command and not a migration because the rule is Python.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from localmail.api.sanitize import too_large_to_scan
from localmail.embedded_images import Blob, cid_map, is_embedded, mark_embedded

#: Messages read and committed at a time. Each brings its HTML body along
#: (1.3 MB at most on the DGX).
BATCH_ROWS = 200

#: Appended to a batch read whose rows are about to be rewritten. This and
#: ``nested_backfill`` each read ``attachments`` and write the whole column
#: back, so without it two of them running together could each undo the
#: other. ``NO KEY``: the lock an ``UPDATE`` of this column takes anyway, which
#: lets a new ``message_labels`` row's foreign-key check through. Both read in
#: ``id`` order, so they queue behind each other and cannot deadlock.
LOCK_ROWS_SQL = " FOR NO KEY UPDATE"

#: ``{lock}`` is ``LOCK_ROWS_SQL`` in a real run and empty in a dry one, which
#: writes nothing and must not hold anything up.
_NEXT_BATCH_SQL = """
SELECT id, attachments, body_html FROM messages
WHERE id > %s
  AND jsonb_typeof(attachments) = 'array' AND attachments <> '[]'::jsonb
ORDER BY id LIMIT %s{lock}
"""


@dataclass(frozen=True, kw_only=True)
class EmbeddedBackfill:
    #: Messages with at least one stored part.
    scanned: int
    #: Those whose stored entries were (or, in a dry run, would be) rewritten,
    #: to set a mark or to drop one that no longer holds.
    changed: int
    #: Those with nothing but embedded images: no longer "with attachments".
    only_embedded: int
    #: Those whose HTML body is past a scan cap, so all their parts count.
    too_large: int


def stored_blobs(cur: psycopg.Cursor, entries: Iterable[Any]) -> dict[str, Blob]:
    """The blob rows the entries name, by lower-case hex. A malformed hash, or
    one with no blob row, is absent."""
    wanted: set[bytes] = set()
    for entry in entries:
        sha = entry.get("sha256") if isinstance(entry, dict) else None
        if not isinstance(sha, str):
            continue
        try:
            wanted.add(bytes.fromhex(sha))
        except ValueError:
            continue
    cur.execute("SELECT sha256, size_bytes, mime_type FROM attachment_blobs"
                " WHERE sha256 = ANY(%s)", (list(wanted),))
    return {bytes(sha).hex(): Blob(size, mime) for sha, size, mime in cur.fetchall()}


def backfill_embedded(
    conn: psycopg.Connection, *, dry_run: bool,
) -> EmbeddedBackfill:
    """Recompute the ``embedded`` mark on every message with stored parts.

    Commits after each batch, so an interrupted run keeps its work; safe to
    re-run, and a row already right is not rewritten. Messages stored while
    it runs are marked by the writer, once the daemon runs this version.
    """
    scanned = changed = only_embedded = too_large = 0
    next_batch = _NEXT_BATCH_SQL.format(lock="" if dry_run else LOCK_ROWS_SQL)
    last_id = 0
    while True:
        with conn.cursor() as cur:
            cur.execute(next_batch, (last_id, BATCH_ROWS))
            batch = cur.fetchall()
            blobs = stored_blobs(cur, (e for _, entries, _ in batch for e in entries))
            for message_id, entries, body_html in batch:
                marked = mark_embedded(entries, body_html, blobs=blobs)
                scanned += 1
                only_embedded += all(is_embedded(e) for e in marked)
                too_large += bool(body_html and cid_map(entries)
                                  and too_large_to_scan(body_html))
                if marked == entries:
                    continue
                changed += 1
                if not dry_run:
                    cur.execute("UPDATE messages SET attachments = %s WHERE id = %s",
                                (Jsonb(marked), message_id))
        conn.commit()
        if not batch:
            return EmbeddedBackfill(scanned=scanned, changed=changed,
                                    only_embedded=only_embedded, too_large=too_large)
        last_id = batch[-1][0]
