# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Store the nested ``multipart/related`` parts of messages stored before #484.

Before #484 the parser did not see a part beside the HTML body in a
``multipart/related`` below the top level (see ``related_parts``), so such a
part has no blob and no entry, and the reading pane shows nothing for it.
Nothing was lost: the bytes are in ``messages.raw_bytes``. This re-reads
them, stores the missing parts as the writer does (``attachments.entry_for``
and ``store_blob``) and **appends** their entries.

Appending only, and never rebuilding the stored list, is deliberate. Entries
are addressed by position (``/v1/messages/{id}/attachments/{index}``), and the
existing ones were written by whatever parser and interpreter stored the
message; a re-parse is not guaranteed to reproduce them. The parser puts
nested parts last for the same reason, so an old message whose stored entries
the parse still reproduces ends up stored exactly as a new one.

A command and not a migration because the rule is Python and it writes to the
blob tree.
"""
from __future__ import annotations

import json
import logging
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from localmail.attachments import entry_for, part_blobs, store_blob
from localmail.embedded_backfill import LOCK_ROWS_SQL, stored_blobs
from localmail.embedded_images import is_embedded, mark_embedded
from localmail.parser import parse_attachments_if_nested

log = logging.getLogger(__name__)

#: Messages read and committed at a time. Their rows stay locked for as long
#: as the batch takes to parse (about 0.3 s on the DGX), so this bounds how
#: long another writer of the same rows waits, not memory: each raw mail is
#: fetched on its own.
BATCH_ROWS = 100

#: Every message: whether one has nested parts is known only once it is
#: parsed. ``{lock}`` is ``LOCK_ROWS_SQL`` in a real run and empty in a dry
#: one.
_NEXT_BATCH_SQL = """
SELECT id, attachments, body_html FROM messages
WHERE id > %s
ORDER BY id LIMIT %s{lock}
"""

#: One mail at a time (35 MB at most on both archives), in binary: the
#: default text format doubles a ``bytea`` in transit.
_RAW_SQL = "SELECT raw_bytes FROM messages WHERE id = %s"

#: What makes two entries the same part of one message.
_IDENTITY_KEYS = ("filename", "sha256", "content_id")


@dataclass(frozen=True, kw_only=True)
class NestedBackfill:
    #: Messages read.
    scanned: int
    #: Those that gained (or, in a dry run, would gain) at least one entry.
    changed: int
    #: Entries appended, over all of them.
    parts: int
    #: Distinct payloads the archive did not hold yet, and their total size.
    new_blobs: int
    new_bytes: int
    #: Messages that had no attachment in search's sense (#365) and now have
    #: one: a nested part the body does not show, or a photo-sized one.
    newly_with_attachments: int
    #: Messages whose raw mail raised in the parser. Left as they were.
    unparsable: int


def _identity(entry: dict[str, Any]) -> str:
    """A hashable form of what identifies an entry. JSON, because the column
    has no CHECK and a stored value may be a list or an object."""
    return json.dumps([entry.get(k) for k in _IDENTITY_KEYS], default=str)


def entries_to_append(
    stored: list[Any], *, top_level: list[dict[str, Any]],
    nested: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The ``nested`` entries a message does not hold yet, in order.

    ``top_level`` and ``nested`` are what the parser makes of the mail today.
    A stored entry is first taken to be a top-level part's if one matches it;
    only what is left over can be a nested part stored already. So a nested
    part with a twin at the top level (same name, bytes and Content-ID) is
    still appended to a message holding only the twin, as the writer stores
    both for a new one.

    Counted, not looked up: a mail may carry one image twice, and both belong
    in the list. The ``embedded`` mark is not part of an entry's identity (a
    stored entry has it, one computed from the mail does not yet). A stored
    value that is not an object is ignored, and so is a stored entry the
    parse no longer reproduces (early versions kept a Content-ID's angle
    brackets): it matches nothing and blocks nothing.

    This is what makes a second run a no-op.
    """
    left = Counter(_identity(e) for e in stored if isinstance(e, dict))
    for entry in top_level:
        key = _identity(entry)
        if left[key]:
            left[key] -= 1
    out: list[dict[str, Any]] = []
    for entry in nested:
        key = _identity(entry)
        if left[key]:
            left[key] -= 1
        else:
            out.append(entry)
    return out


def _counts(entries: list[Any]) -> bool:
    """Whether a message with these entries has attachments, as
    ``search.attachment_presence.HAS_ATTACHMENT_SQL`` reads them."""
    return any(not is_embedded(e) for e in entries)


def backfill_nested(
    conn: psycopg.Connection, *, root: Path, dry_run: bool,
) -> NestedBackfill:
    """Append the nested parts every stored message is missing.

    Commits after each batch, so an interrupted run keeps its work; safe to
    re-run, and a message that already holds its nested parts is not
    rewritten. Messages stored while it runs get their nested parts from the
    writer, once the daemon runs this version.

    The ``embedded`` mark (#365) is recomputed on each message it changes,
    new entries and old, from each part's own MIME type as
    ``write_attachments`` does -- not from the blob row, which keeps the type
    of whichever mail brought those bytes first.

    A real run locks each batch's rows when it reads them (``LOCK_ROWS_SQL``):
    it writes the whole ``attachments`` column back, and so does
    ``embedded_backfill``, so run together either could undo the other.

    A mail the parser now raises on is logged, counted and left alone: it
    parsed when it was stored, but possibly on another interpreter (#314).
    """
    scanned = changed = parts = newly = unparsable = 0
    #: Sizes of the payloads found missing so far, by sha256 hex. In a dry run
    #: nothing lands in `attachment_blobs`, so this is what stops the same
    #: logo being counted once per message that carries it.
    new_blobs: dict[str, int] = {}
    next_batch = _NEXT_BATCH_SQL.format(lock="" if dry_run else LOCK_ROWS_SQL)
    last_id = 0
    while True:
        with conn.cursor() as cur:
            cur.execute(next_batch, (last_id, BATCH_ROWS))
            batch = cur.fetchall()
            for message_id, entries, body_html in batch:
                scanned += 1
                if not isinstance(entries, list):
                    continue
                cur.execute(_RAW_SQL, (message_id,), binary=True)
                raw = cur.fetchone()
                assert raw is not None
                try:
                    attachments = parse_attachments_if_nested(bytes(raw[0]))
                except Exception as exc:
                    unparsable += 1
                    log.warning(
                        "message %d could not be parsed (%s: %s); its nested "
                        "parts, if any, were not stored",
                        message_id, type(exc).__name__, exc)
                    continue
                rows = [entry_for(att) for att in attachments]
                missing = entries_to_append(
                    entries,
                    top_level=[r for r, a in zip(rows, attachments, strict=True)
                               if not a.nested],
                    nested=[r for r, a in zip(rows, attachments, strict=True)
                            if a.nested])
                if not missing:
                    continue
                blobs = stored_blobs(cur, [*entries, *missing])
                for row, att in zip(rows, attachments, strict=True):
                    sha = row["sha256"]
                    if sha not in blobs:
                        new_blobs.setdefault(sha, len(att.payload))
                        if not dry_run:
                            store_blob(cur, att, sha, root=root)
                # Every part of this mail, top-level ones too, by its own
                # type: exactly the map `write_attachments` hands to
                # `mark_embedded`. The rows stay for a stored entry the parse
                # no longer reproduces.
                blobs |= part_blobs(rows, attachments)
                marked = mark_embedded([*entries, *missing], body_html, blobs=blobs)
                changed += 1
                parts += len(missing)
                newly += not _counts(entries) and _counts(marked)
                if not dry_run:
                    cur.execute("UPDATE messages SET attachments = %s WHERE id = %s",
                                (Jsonb(marked), message_id))
        conn.commit()
        if not batch:
            return NestedBackfill(
                scanned=scanned, changed=changed, parts=parts,
                new_blobs=len(new_blobs), new_bytes=sum(new_blobs.values()),
                newly_with_attachments=newly, unparsable=unparsable)
        last_id = batch[-1][0]
