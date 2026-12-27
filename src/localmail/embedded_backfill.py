# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Mark embedded images on messages stored before #365.

The rule (``embedded_images.mark_embedded``) needs only the stored
``body_html`` and ``attachments``, so nothing is re-parsed or re-fetched. A
command and not a migration because the rule is Python.
"""
from __future__ import annotations

from dataclasses import dataclass

import psycopg
from psycopg.types.json import Jsonb

from localmail.embedded_images import is_embedded, mark_embedded

#: Messages read and committed at a time. Each brings its HTML body along
#: (1.3 MB at most on the DGX).
BATCH_ROWS = 200

_NEXT_BATCH_SQL = """
SELECT id, attachments, body_html FROM messages
WHERE id > %s
  AND jsonb_typeof(attachments) = 'array' AND attachments <> '[]'::jsonb
ORDER BY id LIMIT %s
"""


@dataclass(frozen=True)
class EmbeddedBackfill:
    #: Messages with at least one stored part.
    scanned: int
    #: Those whose stored entries were (or, in a dry run, would be) rewritten.
    changed: int
    #: Those with nothing but embedded images: no longer "with attachments".
    only_embedded: int


def backfill_embedded(
    conn: psycopg.Connection, *, dry_run: bool,
) -> EmbeddedBackfill:
    """Recompute the ``embedded`` mark on every message with stored parts.

    Commits after each batch, so an interrupted run keeps its work; safe to
    re-run, and a row already right is not rewritten. Messages stored while
    it runs are marked by the writer.
    """
    scanned = changed = only_embedded = 0
    last_id = 0
    while True:
        with conn.cursor() as cur:
            cur.execute(_NEXT_BATCH_SQL, (last_id, BATCH_ROWS))
            batch = cur.fetchall()
            for message_id, entries, body_html in batch:
                marked = mark_embedded(entries, body_html)
                scanned += 1
                only_embedded += all(is_embedded(e) for e in marked)
                if marked == entries:
                    continue
                changed += 1
                if not dry_run:
                    cur.execute("UPDATE messages SET attachments = %s WHERE id = %s",
                                (Jsonb(marked), message_id))
        conn.commit()
        if not batch:
            return EmbeddedBackfill(scanned, changed, only_embedded)
        last_id = batch[-1][0]
