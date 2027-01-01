# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Repair the Message-Ids an older parser stored with white space (#504).

``' <a@b>'`` is not ``'<a@b>'`` to the dedup, so a mail stored that way and
seen again (a new label, a new UIDVALIDITY, an import) got a second row. This
rewrites the stored ids to what the parser makes of them today, and where that
shows two rows to be one mail it merges them.

**Only rows with identical bytes are merged.** A merge deletes a row, and
losing mail is not acceptable (operator ruling on #503). Two rows under one id
with different bytes both stay, even where sync would fold them today because
only their delivery headers differ (``message_identity``).

The older row survives: clients have known its id for longest, and its chunks
are there. ``/v1/changes`` reports insertions only, so it says nothing about a
merge; the removed id answers 404.

The rule is ``parser.normalize_message_id``, applied in Python and not
restated in SQL: what PostgreSQL's ``btrim`` strips is not what ``str.strip``
does.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

import psycopg

from .parser import normalize_message_id
from .sync import _existing_message_id

log = logging.getLogger(__name__)

#: Rows read at a time; ids and hashes only. Each repaired row is committed on
#: its own, so the daemon never waits for more than one.
BATCH_ROWS = 5000

_NEXT_BATCH_SQL = """
SELECT id, account_id, message_id, in_reply_to, raw_sha256 FROM messages
WHERE id > %s ORDER BY id LIMIT %s
"""


@dataclass(frozen=True, kw_only=True)
class IdRepair:
    #: Messages read, without those a merge removed before their turn.
    scanned: int
    #: Message-Ids rewritten without a merge. A row that a later copy is then
    #: merged into counts here as well.
    renamed: int
    #: In-Reply-To values rewritten on rows that stay, merged or not.
    replies: int
    #: (removed row, the row that now stands for it).
    merged: tuple[tuple[int, int], ...]
    #: Rows left alone because they, or their copy, were gone at the write.
    skipped: int = 0


def _merge(cur: psycopg.Cursor, *, keep: int, drop: int) -> bool:
    """Give ``keep`` the labels of ``drop``, and its arrival date if ``keep`` has
    none, and delete ``drop``. False, and nothing done, when either is gone."""
    # Waits for a label the daemon is storing on either row (its foreign-key
    # check holds the row), so the DELETE below cannot cascade over it.
    cur.execute("SELECT id FROM messages WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
                ([keep, drop],))
    if len(cur.fetchall()) != 2:
        return False
    cur.execute("DELETE FROM message_labels WHERE message_id = %s"
                " RETURNING mailbox_id, uid, flags", (drop,))
    for mailbox_id, uid, flags in cur.fetchall():
        # Both in one folder: the later UID, which is what sync leaves there.
        cur.execute(
            """
            INSERT INTO message_labels (message_id, mailbox_id, uid, flags)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (message_id, mailbox_id) DO UPDATE
               SET uid = EXCLUDED.uid, flags = EXCLUDED.flags
             WHERE message_labels.uid < EXCLUDED.uid
            """, (keep, mailbox_id, uid, flags))
    cur.execute(
        """
        UPDATE messages k SET internal_date = d.internal_date FROM messages d
         WHERE k.id = %s AND d.id = %s AND k.internal_date IS NULL
        """, (keep, drop))
    # No foreign key ties these to the chunks that go with the row.
    cur.execute("DELETE FROM failed_embeddings WHERE chunk_table = 'message_chunks'"
                " AND chunk_id IN (SELECT id FROM message_chunks WHERE message_id = %s)",
                (drop,))
    cur.execute("DELETE FROM messages WHERE id = %s", (drop,))
    return True


def _write_ids(
    cur: psycopg.Cursor, *, row_id: int, message_id: str | None,
    in_reply_to: str | None,
) -> bool:
    """False when the row is gone."""
    cur.execute("UPDATE messages SET message_id = %s, in_reply_to = %s WHERE id = %s",
                (message_id, in_reply_to, row_id))
    return cur.rowcount == 1


def repair_message_ids(
    conn: psycopg.Connection, *, dry_run: bool,
    on_merge: Callable[[int, int], None] | None = None,
) -> IdRepair:
    """Repair every stored Message-Id and In-Reply-To, of all accounts.

    Commits after each repaired row, so an interrupted run keeps its work and
    the next one finds only what is left. ``on_merge`` is called with each
    (removed, kept) pair once it is committed, since a run that stops returns
    nothing and the next one no longer sees the removed row.

    Raises ``UniqueViolation`` when the daemon stores a copy between the lookup
    and the write; the next run merges the two.
    """
    scanned = renamed = replies = skipped = last_id = 0
    merged: dict[int, int] = {}
    #: Who holds a repaired key. A dry run writes none, so without this it
    #: would not see that two padded rows are one mail.
    repaired: dict[tuple[int, str | None, bytes], int] = {}
    while True:
        with conn.cursor() as cur:
            cur.execute(_NEXT_BATCH_SQL, (last_id, BATCH_ROWS))
            batch = cur.fetchall()
            conn.commit()
            for row_id, account_id, stored_id, stored_reply, raw_sha256 in batch:
                if row_id in merged:  # read before the merge, or in a dry run
                    continue
                scanned += 1
                message_id = normalize_message_id(stored_id)
                in_reply_to = normalize_message_id(stored_reply)
                if (message_id, in_reply_to) == (stored_id, stored_reply):
                    continue
                keep, drop = row_id, None
                key = (account_id, message_id, bytes(raw_sha256))
                if message_id != stored_id:
                    twin = repaired.get(key) or _existing_message_id(
                        cur, account_id=account_id, message_id=message_id,
                        raw_sha256=raw_sha256)
                    if twin is not None:
                        keep, drop = sorted((row_id, twin))
                # Same bytes, same In-Reply-To: right for either row of a pair.
                if not dry_run and not (
                    (drop is None or _merge(cur, keep=keep, drop=drop))
                    and _write_ids(cur, row_id=keep, message_id=message_id,
                                   in_reply_to=in_reply_to)
                ):
                    conn.rollback()
                    skipped += 1
                    log.warning("message %d, or its copy, is gone; left alone", row_id)
                    continue
                conn.commit()
                replies += in_reply_to != stored_reply and keep == row_id
                if message_id != stored_id:
                    repaired[key] = keep
                    renamed += drop is None
                if drop is not None:
                    merged[drop] = keep
                    if on_merge is not None:
                        on_merge(drop, keep)
        if not batch:
            return IdRepair(scanned=scanned, renamed=renamed, replies=replies,
                            merged=tuple(merged.items()), skipped=skipped)
        last_id = batch[-1][0]
