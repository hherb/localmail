# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Fetch and store mail that was dropped for sharing a Message-Id (#503).

Before migration 0042 a second, different mail under a stored Message-Id was
not kept. Its label was, on the first one's row. Sync never looks at those
UIDs again, so they have to be found by asking the server.

Reading every body again would take hours, so one cheap FETCH per mail picks
the suspects: a UID with no label, or one whose size or ``Date`` is not the
stored row's. Being a suspect proves nothing (Gmail misreports the size of
about one mail in a thousand); the body is fetched and decides.

A UID with no label is the other half of a pair in one folder. The label row
is keyed by message and mailbox, so the dropped mail's UID overwrote the
stored one's.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
from imapclient.exceptions import IMAPClientError

from .db import DB_CONTENTION_ERRORS
from .imap_dates import aware_internal_date
from .message_identity import date_text
from .parser import parse_message
from .sync import (
    ImapLike,
    _decode_flags,
    find_stored_message,
    process_one_message,
    record_failed_message,
    upsert_label,
)
from .uids import UID_SEARCH_WINDOW, uid_search_specs

log = logging.getLogger(__name__)

#: UIDs per FETCH of size and date, a few hundred bytes each.
FACTS_BATCH = 500

_SIZE = b"RFC822.SIZE"
_DATE = b"BODY.PEEK[HEADER.FIELDS (DATE)]"
_DATE_REPLY = b"BODY[HEADER.FIELDS (DATE)]"

#: The stored ``Date`` header as text, whatever its spelling on the wire.
_STORED_DATE_SQL = """
    (SELECT string_agg(v.value, '')
       FROM jsonb_each(m.headers) h, jsonb_array_elements_text(h.value) v
      WHERE lower(h.key) = 'date')
"""


@dataclass(frozen=True)
class RecoveryResult:
    """``checked``: UIDs asked about. ``recovered``: mails stored that were
    not. ``relinked``: labels moved to the row they belong to. ``failed``:
    recorded in ``failed_messages``. ``no_body``: suspects the server sent
    no body for."""

    checked: int = 0
    recovered: int = 0
    relinked: int = 0
    failed: int = 0
    no_body: int = 0
    skipped_mailboxes: tuple[str, ...] = ()

    def __add__(self, other: RecoveryResult) -> RecoveryResult:
        return RecoveryResult(
            checked=self.checked + other.checked,
            recovered=self.recovered + other.recovered,
            relinked=self.relinked + other.relinked,
            failed=self.failed + other.failed,
            no_body=self.no_body + other.no_body,
            skipped_mailboxes=self.skipped_mailboxes + other.skipped_mailboxes,
        )


@dataclass(frozen=True)
class _Facts:
    """What tells a stored mail from another without its body."""

    size: int
    date: str


def _squeezed(text: str | None) -> str:
    return "".join((text or "").split())


def _batches(uids: list[int]) -> Iterator[list[int]]:
    for start in range(0, len(uids), FACTS_BATCH):
        yield uids[start:start + FACTS_BATCH]


def recover_dropped_messages(
    conn: psycopg.Connection,
    imap: ImapLike,
    *,
    account_id: int,
    attachments_root: Path,
    dry_run: bool,
    progress: Callable[[str], None] | None = None,
) -> RecoveryResult:
    """Store what the server has and the archive dropped, for one account.

    Only UIDs below each mailbox's checkpoint are looked at; later ones are
    sync's. No transaction is held open across IMAP traffic and each mail is
    committed on its own, so an interrupted run keeps what it did.
    """
    mailboxes = conn.execute(
        "SELECT id, name, uidvalidity, uidnext FROM mailboxes"
        " WHERE account_id = %s AND uidnext IS NOT NULL ORDER BY id",
        (account_id,),
    ).fetchall()
    conn.commit()

    total = RecoveryResult()
    # A dry run stores nothing, so it has to remember what it would have
    # stored, or a mail in three folders would count three times.
    pretended: set[bytes] = set()
    for mailbox_id, name, uidvalidity, uidnext in mailboxes:
        try:
            status = imap.select_folder(name)
        except IMAPClientError as exc:
            log.warning("could not select %r: %s", name, exc)
            total += RecoveryResult(skipped_mailboxes=(name,))
            continue
        on_server = status.get(b"UIDVALIDITY") or status.get("UIDVALIDITY")
        if on_server is None or int(on_server) != uidvalidity:
            log.warning("skipping %r: its uidvalidity changed (%s -> %s)",
                        name, uidvalidity, on_server)
            total += RecoveryResult(skipped_mailboxes=(name,))
            continue
        result = _MailboxRecovery(
            conn, imap, account_id=account_id, mailbox_id=mailbox_id,
            mailbox_name=name, attachments_root=attachments_root,
            dry_run=dry_run, pretended=pretended,
        ).run(uidnext)
        total += result
        if progress is not None:
            progress(f"  {name}: {result.checked} checked, "
                     f"{result.recovered} dropped message(s) found")
    return total


class _MailboxRecovery:
    """One selected mailbox. Holds what every step needs, and the counts."""

    def __init__(
        self, conn: psycopg.Connection, imap: ImapLike, *, account_id: int,
        mailbox_id: int, mailbox_name: str, attachments_root: Path,
        dry_run: bool, pretended: set[bytes],
    ) -> None:
        self._conn = conn
        self._imap = imap
        self._account_id = account_id
        self._mailbox_id = mailbox_id
        self._mailbox_name = mailbox_name
        self._attachments_root = attachments_root
        self._dry_run = dry_run
        self._pretended = pretended
        self._settled: set[int] = set()
        self._result = RecoveryResult()

    def run(self, uidnext: int) -> RecoveryResult:
        stored = self._stored_facts()
        skip = self._failed_uids()
        uids: set[int] = set()
        for spec in uid_search_specs(1, uidnext, window=UID_SEARCH_WINDOW):
            uids.update(self._imap.search(["UID", spec]))
        wanted = sorted(u for u in uids if u < uidnext and u not in skip)

        suspects = []
        for chunk in _batches(wanted):
            for uid, facts in self._server_facts(chunk).items():
                self._result += RecoveryResult(checked=1)
                if stored.get(uid) != facts:
                    suspects.append(uid)
        for uid in suspects:
            self._settle(uid)
        return self._result

    def _stored_facts(self) -> dict[int, _Facts]:
        rows = self._conn.execute(
            f"SELECT l.uid, m.size_bytes, {_STORED_DATE_SQL}"  # noqa: S608
            "  FROM message_labels l JOIN messages m ON m.id = l.message_id"
            " WHERE l.mailbox_id = %s", (self._mailbox_id,),
        ).fetchall()
        self._conn.commit()
        return {int(uid): _Facts(size, _squeezed(date)) for uid, size, date in rows}

    def _failed_uids(self) -> set[int]:
        """Those have no label either, and `retry-failed` owns them."""
        rows = self._conn.execute(
            "SELECT uid FROM failed_messages WHERE account_id = %s AND mailbox_id = %s",
            (self._account_id, self._mailbox_id),
        ).fetchall()
        self._conn.commit()
        return {int(row[0]) for row in rows}

    def _server_facts(self, uids: list[int]) -> dict[int, _Facts]:
        return {
            int(uid): _Facts(
                int(data[_SIZE]),
                date_text(parse_message(data.get(_DATE_REPLY) or b"").headers))
            for uid, data in self._imap.fetch(uids, [_SIZE, _DATE]).items()
            if _SIZE in data
        }

    def _labelled_row(self, uid: int) -> int | None:
        row = self._conn.execute(
            "SELECT message_id FROM message_labels WHERE mailbox_id = %s AND uid = %s",
            (self._mailbox_id, uid)).fetchone()
        return None if row is None else int(row[0])

    def _uid_of(self, message_db_id: int) -> int | None:
        row = self._conn.execute(
            "SELECT uid FROM message_labels WHERE mailbox_id = %s AND message_id = %s",
            (self._mailbox_id, message_db_id)).fetchone()
        return None if row is None else int(row[0])

    def _settle(self, uid: int) -> None:
        """Make ``uid`` lead to the row that holds its mail, storing it if none does."""
        if uid in self._settled:
            return
        self._settled.add(uid)
        data = self._imap.fetch(
            [uid], [b"BODY.PEEK[]", b"FLAGS", b"INTERNALDATE"]).get(uid) or {}
        raw = data.get(b"BODY[]")
        if not raw:
            self._result += RecoveryResult(no_body=1)
            return
        parsed = parse_message(raw)
        with self._conn.cursor() as cur:
            row_id = find_stored_message(cur, account_id=self._account_id, parsed=parsed)
        labelled = self._labelled_row(uid)
        other_uid = None if row_id is None else self._uid_of(row_id)
        self._conn.commit()

        if row_id is not None and row_id == labelled:
            return
        if row_id is not None and labelled is None and other_uid is not None:
            # The row's label names another UID of this folder: a true second
            # copy, or a dropped mail that took the label. Its body tells.
            self._settle(other_uid)
            still_there = self._uid_of(row_id) is not None
            self._conn.commit()
            if still_there:
                return
        if row_id is None and parsed.raw_sha256 not in self._pretended:
            counted = RecoveryResult(recovered=1)
        else:
            counted = RecoveryResult(relinked=1)
        if self._dry_run:
            self._pretended.add(parsed.raw_sha256)
            self._result += counted
            return
        self._result += (
            counted if self._store(uid, raw, data, row_id) else RecoveryResult(failed=1))

    def _store(self, uid: int, raw: bytes, data: dict, row_id: int | None) -> bool:
        flags = _decode_flags(data.get(b"FLAGS"))
        try:
            with self._conn.transaction():
                self._drop_label(uid)
                if row_id is None:
                    process_one_message(
                        self._conn, account_id=self._account_id,
                        mailbox_id=self._mailbox_id, uid=uid, raw=raw, flags=flags,
                        attachments_root=self._attachments_root,
                        internal_date=aware_internal_date(data.get(b"INTERNALDATE")))
                else:
                    upsert_label(self._conn, message_db_id=row_id,
                                 mailbox_id=self._mailbox_id, uid=uid, flags=flags)
        except DB_CONTENTION_ERRORS:
            raise  # not the mail's fault; the command is safe to re-run
        except Exception as exc:
            log.exception("could not store UID %s of %r", uid, self._mailbox_name)
            # Again, the first was rolled back: left behind, the wrong label
            # would make every `retry-failed` collide on (mailbox, uid).
            self._drop_label(uid)
            record_failed_message(
                self._conn, account_id=self._account_id, mailbox_id=self._mailbox_id,
                uid=uid, raw=raw, exc=exc)
            self._conn.commit()
            return False
        self._conn.commit()
        return True

    def _drop_label(self, uid: int) -> None:
        """(mailbox, uid) names one mail, so another row's label there is the
        wrong one this module exists to correct."""
        self._conn.execute(
            "DELETE FROM message_labels WHERE mailbox_id = %s AND uid = %s",
            (self._mailbox_id, uid))
