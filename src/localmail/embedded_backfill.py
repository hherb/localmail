# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Mark embedded images on messages stored before #365.

The rule (``embedded_images``) needs the stored ``body_html`` and
``attachments``, and each part's size and MIME type. The ``attachment_blobs``
row has the size, but its type is that of whichever mail brought those bytes
first, which need not be this mail's (#487). So a message whose mark rests on
a type (``embedded_images.rests_on_type``) has its raw mail re-read for each
part's own, as the writer and ``nested_backfill`` have it; no other message
is re-parsed. A command and not a migration because the rule is Python.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from localmail.api.sanitize import too_large_to_scan
from localmail.attachments import entry_for, part_blobs
from localmail.embedded_images import (
    Blob,
    cid_map,
    is_embedded,
    mark_shown,
    rests_on_type,
    shown_parts,
)
from localmail.parser import parse_attachments

log = logging.getLogger(__name__)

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


#: One mail at a time (35 MB at most on both archives), in binary: the
#: default text format doubles a ``bytea`` in transit.
_RAW_SQL = "SELECT raw_bytes FROM messages WHERE id = %s"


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
    #: Those whose mark rests on a part's own MIME type and whose raw mail
    #: raised in the parser. Left as they were.
    unparsable: int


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


def with_own_types(
    rows: Mapping[str, Blob], own: Mapping[str, Blob],
) -> dict[str, Blob]:
    """``rows`` (blob rows, by sha256 hex) with each blob the mail itself
    holds described by the mail (``attachments.part_blobs``) instead.

    A part of the mail that no row names stays unknown, as it is for a
    message that is not re-read at all: whether a mail is re-read must not
    change the answer for a part whose mark does not rest on a type.
    """
    return {sha: own.get(sha, blob) for sha, blob in rows.items()}


def _own_blobs(cur: psycopg.Cursor, message_id: int) -> dict[str, Blob] | None:
    """Each part of the stored mail by its own size and type, or ``None``
    (logged) for a mail the parser now raises on: it parsed when it was
    stored, but possibly on another interpreter (#314)."""
    cur.execute(_RAW_SQL, (message_id,), binary=True)
    raw = cur.fetchone()
    assert raw is not None
    try:
        parts = parse_attachments(bytes(raw[0]))
    except Exception as exc:
        log.warning(
            "message %d could not be parsed (%s: %s); its embedded-image "
            "marks were left as they were",
            message_id, type(exc).__name__, exc)
        return None
    return part_blobs([entry_for(part) for part in parts], parts)


def backfill_embedded(
    conn: psycopg.Connection, *, dry_run: bool,
) -> EmbeddedBackfill:
    """Recompute the ``embedded`` mark on every message with stored parts.

    Commits after each batch, so an interrupted run keeps its work; safe to
    re-run, and a row already right is not rewritten. Messages stored while
    it runs are marked by the writer, once the daemon runs this version.

    A part is judged by its own MIME type, as the writer judges it, wherever
    the type decides (see the module docstring). A mail that would have to be
    re-read for that and no longer parses is logged, counted and left alone:
    the blob row's type is the one thing known to be unreliable there.
    """
    scanned = changed = only_embedded = too_large = unparsable = 0
    next_batch = _NEXT_BATCH_SQL.format(lock="" if dry_run else LOCK_ROWS_SQL)
    last_id = 0
    while True:
        with conn.cursor() as cur:
            cur.execute(next_batch, (last_id, BATCH_ROWS))
            batch = cur.fetchall()
            rows = stored_blobs(cur, (e for _, entries, _ in batch for e in entries))
            for message_id, entries, body_html in batch:
                scanned += 1
                too_large += bool(body_html and cid_map(entries)
                                  and too_large_to_scan(body_html))
                shown = shown_parts(entries, body_html)
                blobs: Mapping[str, Blob] = rows
                if rests_on_type(entries, shown, blobs=rows):
                    own = _own_blobs(cur, message_id)
                    if own is None:
                        unparsable += 1
                        only_embedded += all(is_embedded(e) for e in entries)
                        continue
                    blobs = with_own_types(rows, own)
                marked = mark_shown(entries, shown, blobs=blobs)
                only_embedded += all(is_embedded(e) for e in marked)
                if marked == entries:
                    continue
                changed += 1
                if not dry_run:
                    cur.execute("UPDATE messages SET attachments = %s WHERE id = %s",
                                (Jsonb(marked), message_id))
        conn.commit()
        if not batch:
            return EmbeddedBackfill(
                scanned=scanned, changed=changed, only_embedded=only_embedded,
                too_large=too_large, unparsable=unparsable)
        last_id = batch[-1][0]
