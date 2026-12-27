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
nested parts last for the same reason, so an old message ends up stored
exactly as a new one.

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

from localmail.attachments import entry_for, store_blob
from localmail.embedded_backfill import stored_blobs
from localmail.embedded_images import Blob, is_embedded, mark_embedded
from localmail.parser import parse_nested_attachments

log = logging.getLogger(__name__)

#: Messages read and committed at a time. Each brings its whole raw mail
#: along (35 MB at most on both archives), so this bounds memory, not speed.
BATCH_ROWS = 20

#: Every message: whether one has nested parts is known only once it is
#: parsed. A full pass read 9.2 GB in about two minutes on the DGX.
_NEXT_BATCH_SQL = """
SELECT id, raw_bytes, attachments, body_html FROM messages
WHERE id > %s
ORDER BY id LIMIT %s
"""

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
    stored: list[Any], nested: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The ``nested`` entries a message does not hold yet, in order.

    Counted, not looked up: a mail may carry one image twice under the same
    name and Content-ID, and both belong in the list. The ``embedded`` mark is
    not part of an entry's identity (a stored entry has it, one computed from
    the mail does not yet). A stored value that is not an object is ignored.

    This is what makes a second run a no-op. Its one imprecision: a nested
    part identical in name, bytes and id to a *top-level* one is taken as
    stored already. The reading pane resolves that id either way.
    """
    have = Counter(_identity(e) for e in stored if isinstance(e, dict))
    out: list[dict[str, Any]] = []
    for entry in nested:
        key = _identity(entry)
        if have[key]:
            have[key] -= 1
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
    rewritten. The ``embedded`` mark (#365) is recomputed on each message it
    changes, new entries and old. Messages stored while it runs get their
    nested parts from the writer, once the daemon runs this version.

    A mail the parser now raises on is logged, counted and left alone: it
    parsed when it was stored, but possibly on another interpreter (#314).
    """
    scanned = changed = parts = newly = unparsable = 0
    #: Sizes of the payloads found missing so far, by sha256 hex. In a dry run
    #: nothing lands in `attachment_blobs`, so this is what stops the same
    #: logo being counted once per message that carries it.
    new_blobs: dict[str, int] = {}
    last_id = 0
    while True:
        with conn.cursor() as cur:
            cur.execute(_NEXT_BATCH_SQL, (last_id, BATCH_ROWS))
            batch = cur.fetchall()
            for message_id, raw, entries, body_html in batch:
                scanned += 1
                if not isinstance(entries, list):
                    continue
                try:
                    nested = parse_nested_attachments(bytes(raw))
                except Exception as exc:
                    unparsable += 1
                    log.warning(
                        "message %d could not be parsed (%s: %s); its nested "
                        "parts, if any, were not stored",
                        message_id, type(exc).__name__, exc)
                    continue
                rows = [entry_for(att) for att in nested]
                missing = entries_to_append(entries, rows)
                if not missing:
                    continue
                blobs = stored_blobs(cur, [*entries, *missing])
                for row, att in zip(rows, nested, strict=True):
                    sha = row["sha256"]
                    if sha not in blobs:
                        new_blobs.setdefault(sha, len(att.payload))
                        if not dry_run:
                            store_blob(cur, att, sha, root=root)
                    # The part's own type, as `write_attachments` judges a
                    # new message, not the blob row's: that keeps the type of
                    # whichever mail brought these bytes first.
                    blobs[sha] = Blob(len(att.payload), att.mime_type)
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
