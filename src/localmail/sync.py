# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Sync an IMAP account into PostgreSQL.

Per-mailbox algorithm:
    1. SELECT the mailbox; capture server UIDVALIDITY and UIDNEXT.
    2. If UIDVALIDITY changed (or we've never synced this mailbox) -> drop the
       message_labels rows for this mailbox and re-link by re-fetching all UIDs.
    3. Otherwise fetch only UIDs > stored uidnext.
    4. Per message: upsert into `messages` (per-account dedup: the same
       Message-Id and content, or the same bytes when it has no Message-Id;
       see `message_identity`); upsert `message_labels` row;
       on first insertion of a message that has attachments, write them under
       the attachments root and store the JSONB index.
    5. Checkpoint mailbox.uidnext every batch so a crash doesn't lose progress.
"""

from __future__ import annotations

import hashlib
import logging
import traceback
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Protocol

import psycopg
from imapclient.exceptions import IMAPClientError
from psycopg.types.json import Jsonb

from .attachments import write_attachments
from .config import AccountConfig
from .db import DB_CONTENTION_ERRORS
from .fetch_retry import (
    DEFAULT_MAX_BODY_FETCH_HOLD_S,
    clear_attempts,
    clear_mailbox as clear_mailbox_holds,
    db_now,
    hold_expired,
    load_attempts,
    mark_gave_up,
    reclaim_below,
    record_attempt,
)
from .imap_dates import aware_internal_date
from .message_identity import content_differences, message_content
from .parser import ParsedMessage, parse_message
from .uids import (
    UID_SEARCH_WINDOW,
    checkpoint_uidnext,
    max_label_uid,
    next_uid_after,
    should_reallocate_uid,
    uid_search_specs,
)

log = logging.getLogger(__name__)

BATCH_SIZE = 50

# How many stored mails with one Message-Id a new one is compared with. Bounds
# the bodies read for one arriving mail when a sender reuses an ID for ever.
MAX_SAME_ID_COMPARED = 20


# --- IMAP client surface we depend on ----------------------------------------


class ImapLike(Protocol):
    """The subset of imapclient.IMAPClient that sync.py actually calls.

    Defined as a Protocol so tests can pass in an in-memory fake.
    """

    def list_folders(self) -> list[tuple]: ...
    def select_folder(self, folder: str) -> dict: ...
    def search(self, criteria) -> list[int]: ...
    def fetch(self, uids: list[int], data: list) -> dict: ...


# --- DB helpers ---------------------------------------------------------------


@dataclass
class MailboxRow:
    id: int
    name: str
    uidvalidity: int | None
    uidnext: int | None


def upsert_mailbox(
    conn: psycopg.Connection,
    *,
    account_id: int,
    name: str,
    delimiter: str | None,
    flags: list[str],
) -> MailboxRow:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO mailboxes (account_id, name, delimiter, flags)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (account_id, name) DO UPDATE SET
                delimiter = EXCLUDED.delimiter,
                flags     = EXCLUDED.flags
            RETURNING id, name, uidvalidity, uidnext
            """,
            (account_id, name, delimiter, flags),
        )
        row = cur.fetchone()
        assert row is not None
        return MailboxRow(id=row[0], name=row[1], uidvalidity=row[2], uidnext=row[3])


def _existing_message_id(
    cur: psycopg.Cursor, *, account_id: int, message_id: str | None, raw_sha256: bytes
) -> int | None:
    """The row holding exactly these bytes under this Message-Id, if any."""
    # Two statements, one per partial unique index: `IS NOT DISTINCT FROM`
    # would cover both cases and use neither index.
    if message_id is not None:
        cur.execute(
            """
            SELECT id FROM messages
            WHERE account_id=%s AND message_id=%s AND raw_sha256=%s
            """,
            (account_id, message_id, raw_sha256),
        )
    else:
        cur.execute(
            """
            SELECT id FROM messages
            WHERE account_id=%s AND message_id IS NULL AND raw_sha256=%s
            """,
            (account_id, raw_sha256),
        )
    row = cur.fetchone()
    return row[0] if row else None


def _stored_copy_id(
    cur: psycopg.Cursor, *, account_id: int, message_id: str, raw: bytes
) -> int | None:
    """The row that is the same message in other bytes, if any (#503).

    Compares with the newest ``MAX_SAME_ID_COMPARED`` rows of that Message-Id,
    one body in memory at a time. A copy of an older one is stored again, which
    loses nothing.
    """
    cur.execute(
        """
        SELECT id FROM messages WHERE account_id=%s AND message_id=%s
        ORDER BY id DESC LIMIT %s
        """,
        (account_id, message_id, MAX_SAME_ID_COMPARED),
    )
    candidates = [int(row[0]) for row in cur.fetchall()]
    if not candidates:
        return None
    content = message_content(raw)
    differences: tuple[str, ...] = ()
    for candidate in candidates:
        cur.execute("SELECT raw_bytes FROM messages WHERE id=%s", (candidate,))
        row = cur.fetchone()
        if row is None:  # deleted since the first query
            continue
        differences = content_differences(message_content(bytes(row[0])), content)
        if not differences:
            return candidate
    # %r: a stranger chose the ID.
    log.info(
        "a different message with the Message-Id %r of stored message %s: "
        "keeping both (they differ in %s)",
        message_id, candidates[-1], ", ".join(differences),
    )
    return None


def find_stored_message(
    cur: psycopg.Cursor, *, account_id: int, parsed: ParsedMessage
) -> int | None:
    """The row ``parsed`` is a copy of, or None when it is not stored yet."""
    existing = _existing_message_id(
        cur, account_id=account_id, message_id=parsed.message_id,
        raw_sha256=parsed.raw_sha256,
    )
    if existing is None and parsed.message_id is not None:
        existing = _stored_copy_id(
            cur, account_id=account_id, message_id=parsed.message_id,
            raw=parsed.raw_bytes,
        )
    return existing


def upsert_message(
    conn: psycopg.Connection,
    *,
    account_id: int,
    parsed: ParsedMessage,
    internal_date: datetime | None = None,
) -> tuple[int, bool]:
    """Return (message_db_id, inserted_now).

    ``internal_date`` is the IMAP server's INTERNALDATE for the message
    (RFC 3501) — "when did this email arrive at the mailbox". When
    supplied, it lands in ``messages.internal_date`` and drives the
    canonical "newest first" sort. None is acceptable (parser-only
    callers, retry-failed paths) and leaves the column NULL until a
    later ``localmail backfill-internal-date`` pass populates it.
    """
    with conn.cursor() as cur:
        existing = find_stored_message(cur, account_id=account_id, parsed=parsed)
        if existing is not None:
            return existing, False

        cur.execute(
            """
            INSERT INTO messages (
                account_id, message_id, raw_sha256, in_reply_to, refs,
                subject, from_addr, from_name, to_addrs, cc_addrs, bcc_addrs,
                date_sent, internal_date, headers, body_text, body_html,
                raw_bytes, size_bytes
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s
            )
            ON CONFLICT DO NOTHING
            RETURNING id
            """,
            (
                account_id,
                parsed.message_id,
                parsed.raw_sha256,
                parsed.in_reply_to,
                parsed.refs,
                parsed.subject,
                parsed.from_addr,
                parsed.from_name,
                parsed.to_addrs,
                parsed.cc_addrs,
                parsed.bcc_addrs,
                parsed.date_sent,
                internal_date,
                Jsonb(parsed.headers),
                parsed.body_text,
                parsed.body_html,
                parsed.raw_bytes,
                parsed.size_bytes,
            ),
        )
        row = cur.fetchone()
        if row is not None:
            return row[0], True
        # Lost a race: a concurrent writer (the daemon runs an IDLE thread on
        # INBOX and a poll thread on other folders per account, and Gmail
        # delivers the same Message-Id to several labels at once) inserted this
        # message between our existence check and INSERT. ON CONFLICT DO NOTHING
        # suppressed the duplicate insert; re-read the winner's id so this call
        # returns the shared row instead of raising UniqueViolation and being
        # recorded as a spurious poison-pill in failed_messages.
        #
        # The re-read seeing the winner's row depends on READ COMMITTED (psycopg's
        # default): the conflicting INSERT blocks on the speculative-insert lock
        # until the winner commits or aborts, and this SELECT then takes a fresh
        # per-statement snapshot that includes it. Under REPEATABLE READ the
        # INSERT raises SerializationFailure instead — do not raise the isolation
        # level on the sync path without revisiting this.
        existing = _existing_message_id(
            cur,
            account_id=account_id,
            message_id=parsed.message_id,
            raw_sha256=parsed.raw_sha256,
        )
        if existing is None:
            # DO NOTHING has no conflict target (the dedup key spans two partial
            # unique indexes, so one target can't cover both), which means it
            # also swallows a violation of some *other* unique constraint — e.g.
            # a desynced messages_id_seq after a restore without setval. Fail
            # loudly and legibly rather than returning None as an id.
            raise RuntimeError(
                "INSERT INTO messages conflicted but no row matches the dedup key "
                f"(account_id={account_id}, message_id={parsed.message_id!r}, "
                f"raw_sha256={parsed.raw_sha256.hex()}): the conflict came from an "
                "unexpected constraint, not the per-account Message-Id/raw-SHA "
                "dedup indexes"
            )
        return existing, False


def upsert_label(
    conn: psycopg.Connection,
    *,
    message_db_id: int,
    mailbox_id: int,
    uid: int,
    flags: list[str],
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO message_labels (message_id, mailbox_id, uid, flags)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (message_id, mailbox_id) DO UPDATE SET
                uid   = EXCLUDED.uid,
                flags = EXCLUDED.flags
            """,
            (message_db_id, mailbox_id, uid, flags),
        )


def set_message_attachments(
    conn: psycopg.Connection, *, message_db_id: int, rows: list[dict]
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE messages SET attachments = %s WHERE id = %s",
            (Jsonb(rows), message_db_id),
        )


def update_mailbox_progress(
    conn: psycopg.Connection,
    *,
    mailbox_id: int,
    uidvalidity: int,
    uidnext: int,
    last_sync_at: datetime | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE mailboxes
               SET uidvalidity  = %s,
                   uidnext      = %s,
                   last_sync_at = COALESCE(%s, last_sync_at)
             WHERE id = %s
            """,
            (uidvalidity, uidnext, last_sync_at, mailbox_id),
        )


def clear_mailbox_labels(conn: psycopg.Connection, mailbox_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM message_labels WHERE mailbox_id = %s", (mailbox_id,))


# --- per-message processing (shared by live sync and retry) ------------------


def process_one_message(
    conn: psycopg.Connection,
    *,
    account_id: int,
    mailbox_id: int,
    uid: int,
    raw: bytes,
    flags: list[str],
    attachments_root: Path,
    internal_date: datetime | None = None,
) -> tuple[int, bool]:
    """Parse one IMAP message, upsert it, link the label, write attachments.

    Returns `(message_db_id, did_insert)`. Caller is responsible for any
    surrounding transaction / savepoint. ``internal_date`` is the IMAP
    INTERNALDATE for new inserts; pass None when retrying a previously
    failed message (the original INTERNALDATE wasn't captured in
    ``failed_messages``), and the column will be left NULL for a later
    backfill pass.
    """
    parsed = parse_message(raw)
    db_id, did_insert = upsert_message(
        conn, account_id=account_id, parsed=parsed, internal_date=internal_date,
    )
    upsert_label(
        conn,
        message_db_id=db_id,
        mailbox_id=mailbox_id,
        uid=uid,
        flags=flags,
    )
    if did_insert and parsed.attachments:
        rows = write_attachments(conn, parsed, root=attachments_root)
        set_message_attachments(conn, message_db_id=db_id, rows=rows)
    return db_id, did_insert


def record_failed_message(
    conn: psycopg.Connection,
    *,
    account_id: int,
    mailbox_id: int,
    uid: int,
    raw: bytes,
    exc: BaseException,
) -> None:
    """Persist the raw bytes + exception details so a future `retry-failed`
    can re-attempt the message after a parser/sync fix, without re-fetching
    from IMAP.

    Idempotent on `(account_id, mailbox_id, uid)`: a re-raised failure
    overwrites the prior record and bumps `retry_count`.

    A failure to write the row is logged and swallowed, except a
    `db.DB_CONTENTION_ERRORS` one, which is re-raised after the savepoint
    rollback (#441).
    """
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    sha = hashlib.sha256(raw).digest()
    with conn.cursor() as cur:
        cur.execute("SAVEPOINT fail_log")
        try:
            cur.execute(
                """
                INSERT INTO failed_messages
                    (account_id, mailbox_id, uid, raw_bytes, raw_sha256,
                     error_class, error_message, error_traceback)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (account_id, mailbox_id, uid) DO UPDATE SET
                    raw_bytes       = EXCLUDED.raw_bytes,
                    raw_sha256      = EXCLUDED.raw_sha256,
                    error_class     = EXCLUDED.error_class,
                    error_message   = EXCLUDED.error_message,
                    error_traceback = EXCLUDED.error_traceback,
                    failed_at       = now(),
                    retry_count     = failed_messages.retry_count + 1,
                    last_retry_at   = now()
                """,
                (
                    account_id, mailbox_id, uid, raw, sha,
                    type(exc).__name__, str(exc), tb,
                ),
            )
            cur.execute("RELEASE SAVEPOINT fail_log")
        except Exception as log_exc:
            contended = isinstance(log_exc, DB_CONTENTION_ERRORS)
            if contended:
                # If swallowed, sync would advance uidnext past a message
                # recorded nowhere: let each caller's contention handling
                # apply (#441). Logged before the rollback so a failing
                # rollback cannot lose it.
                log.warning(
                    "could not record failed message UID %s in mailbox %s: DB "
                    "contention; re-raising: %s: %s", uid, mailbox_id,
                    type(log_exc).__name__, log_exc)
            cur.execute("ROLLBACK TO SAVEPOINT fail_log")
            cur.execute("RELEASE SAVEPOINT fail_log")
            if contended:
                raise
            log.exception(
                "could not record failed message UID %s in mailbox %s; "
                "skipping log row",
                uid, mailbox_id,
            )


def retry_failed_messages(
    conn: psycopg.Connection,
    *,
    attachments_root: Path,
    account_id: int | None = None,
) -> tuple[int, int]:
    """Re-attempt every row in `failed_messages` (optionally scoped to one
    account). Successful re-imports DELETE the row; failures bump retry_count.
    Returns `(succeeded, still_failing)`.

    A row belonging to an **archive** account is retried under a freshly
    allocated UID (#215). Its stored UID is synthetic, and if a later import
    consumed it in the meantime, replaying it collides on
    ``UNIQUE (mailbox_id, uid)`` on every attempt, forever. A live account's UID
    is the server's truth and is always replayed verbatim -- a collision there
    is a genuine invariant violation worth surfacing rather than papering over.

    A `db.DB_CONTENTION_ERRORS` failure is re-raised rather than recorded
    (#437), so the command stops and can be re-run.
    """
    sql = """
        SELECT f.id, f.account_id, f.mailbox_id, f.uid, f.raw_bytes, a.auth_method
        FROM failed_messages f
        JOIN accounts a ON a.id = f.account_id
        {where}
        ORDER BY f.id
    """.format(where="WHERE f.account_id = %s" if account_id is not None else "")
    params: tuple = (account_id,) if account_id is not None else ()

    succeeded = 0
    still_failing = 0
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()

    for row_id, acct_id, mailbox_id, uid, raw, auth_method in rows:
        attempt_uid = (
            next_uid_after(max_label_uid(conn, mailbox_id))
            if should_reallocate_uid(auth_method)
            else int(uid)
        )
        with conn.cursor() as cur:
            cur.execute("SAVEPOINT retry")
        try:
            process_one_message(
                conn,
                account_id=acct_id,
                mailbox_id=mailbox_id,
                uid=attempt_uid,
                raw=bytes(raw),
                flags=[],  # flags weren't stored; safe default
                attachments_root=attachments_root,
            )
            with conn.cursor() as cur:
                cur.execute("RELEASE SAVEPOINT retry")
                cur.execute("DELETE FROM failed_messages WHERE id = %s", (row_id,))
            conn.commit()
            succeeded += 1
        except Exception as exc:
            contended = isinstance(exc, DB_CONTENTION_ERRORS)
            if contended:
                # Contention is not the message's fault: stop, leaving its
                # retry_count alone; rows already retried are committed (#437).
                # Logged before the rollback so a failing rollback cannot lose it.
                log.warning(
                    "retry-failed: DB contention on failed_messages id=%s uid=%s "
                    "mailbox_id=%s after %d recovered; stopping, re-run it: %s: %s",
                    row_id, uid, mailbox_id, succeeded, type(exc).__name__, exc)
            with conn.cursor() as cur:
                cur.execute("ROLLBACK TO SAVEPOINT retry")
                cur.execute("RELEASE SAVEPOINT retry")
            if contended:
                raise
            # Re-record under the *stored* uid, not `attempt_uid`: the row is
            # keyed UNIQUE (account_id, mailbox_id, uid), so this upserts the
            # same row and bumps retry_count instead of accumulating a new row
            # per re-allocated attempt.
            record_failed_message(
                conn,
                account_id=acct_id,
                mailbox_id=mailbox_id,
                uid=int(uid),
                raw=bytes(raw),
                exc=exc,
            )
            conn.commit()
            still_failing += 1
    return succeeded, still_failing


@dataclass(frozen=True)
class BackfillResult:
    """What one ``backfill_internal_date`` pass did, per account.

    ``scanned`` counts distinct messages asked about and ``updated`` the rows
    whose stored value changed. Of the scanned messages the server did not
    date, ``missing`` were not returned at all (expunged or moved since sync)
    and ``unusable`` were returned without a usable INTERNALDATE (absent,
    unparseable, or naive); both keep whatever value they had.
    ``skipped_mailboxes`` could not be read (SELECT refused, or UIDVALIDITY
    changed), so a message labelled only there is in no count at all.
    """

    scanned: int
    updated: int
    missing: int
    unusable: int = 0
    skipped_mailboxes: tuple[str, ...] = ()


def backfill_internal_date(
    conn: psycopg.Connection,
    imap: "ImapLike",
    *,
    account_id: int,
    refetch: bool = False,
    progress: Callable[[str], None] | None = None,
) -> BackfillResult:
    """Set ``messages.internal_date`` from INTERNALDATE re-fetched over IMAP.

    By default only rows that are NULL when read are asked about:
    pre-migration-0018 syncs did not store INTERNALDATE, and sync stores NULL
    for one it cannot use. With ``refetch`` every row of the account is asked
    about and overwritten with the server's value; that repairs rows stored
    before #415, which hold host-local time read in the Postgres session zone
    and so are off by the difference between the two (it varied as the host's
    zone did, so no SQL offset can undo it).

    A message labelled in several mailboxes gets the **earliest** INTERNALDATE
    any of them reports. Gmail reports one value for all labels; elsewhere a
    copy a client APPENDed into another folder can carry a later one, and the
    earliest is when the message arrived. Only body-free FETCHes are issued.

    Each mailbox is committed as soon as it is fetched, and no transaction is
    held open across IMAP traffic, so an interrupted run keeps what it did;
    every row it wrote holds an instant some mailbox reported. A mailbox
    whose SELECT is refused or whose ``uidvalidity`` no longer matches ours is
    skipped and reported: its UIDs are stale, and since sync never rewrites
    ``internal_date`` on an existing row, the remedy is ``localmail sync``
    followed by another backfill. A connection-level error propagates.
    """
    def _emit(msg: str) -> None:
        if progress is not None:
            progress(msg)

    # Rows dated earlier in this pass stay candidates, or a later mailbox's
    # earlier copy would be missed once the first mailbox's write commits.
    only_null = "" if refetch else (
        "AND (m.internal_date IS NULL OR m.id = ANY(%(seen)s))"
    )
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, name, uidvalidity FROM mailboxes WHERE account_id = %s",
            (account_id,),
        )
        mailboxes = cur.fetchall()
    conn.commit()

    scanned: set[int] = set()
    answered: set[int] = set()
    skipped: list[str] = []
    original: dict[int, datetime | None] = {}
    earliest: dict[int, datetime] = {}
    for mb_id, mb_name, expected_uidvalidity in mailboxes:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT m.id, ml.uid, m.internal_date
                      FROM messages m
                      JOIN message_labels ml ON ml.message_id = m.id
                     WHERE ml.mailbox_id = %(mb)s {only_null}""",
                {"mb": mb_id, "seen": list(original)},
            )
            rows = cur.fetchall()
        conn.commit()  # no transaction (or its locks) held across IMAP traffic
        if not rows:
            continue

        try:
            select_resp = imap.select_folder(mb_name)
        except IMAPClientError as exc:
            log.warning("could not select %s for backfill: %s", mb_name, exc)
            skipped.append(mb_name)
            continue
        server_uidvalidity = (
            select_resp.get(b"UIDVALIDITY") or select_resp.get("UIDVALIDITY")
        )
        if server_uidvalidity is not None and expected_uidvalidity is not None \
                and int(server_uidvalidity) != int(expected_uidvalidity):
            log.warning(
                "skipping %s: uidvalidity changed (%s -> %s); run `localmail "
                "sync`, then re-run backfill-internal-date",
                mb_name, expected_uidvalidity, server_uidvalidity,
            )
            skipped.append(mb_name)
            continue

        msg_ids_by_uid = {int(uid): int(mid) for mid, uid, _ in rows}
        for mid, _, stored in rows:
            original.setdefault(int(mid), stored)
        scanned.update(msg_ids_by_uid.values())
        lowered: set[int] = set()
        for chunk in _batches(sorted(msg_ids_by_uid), BATCH_SIZE):
            for uid_key, data in imap.fetch(chunk, [b"INTERNALDATE"]).items():
                mid = msg_ids_by_uid.get(int(uid_key))
                if mid is None:
                    continue
                answered.add(mid)
                when = aware_internal_date(
                    data.get(b"INTERNALDATE") or data.get("INTERNALDATE")
                )
                if when is not None and (mid not in earliest or when < earliest[mid]):
                    earliest[mid] = when
                    lowered.add(mid)
        with conn.cursor() as cur:
            for mid in lowered:
                cur.execute(
                    "UPDATE messages SET internal_date = %s "
                    "WHERE id = %s AND internal_date IS DISTINCT FROM %s",
                    (earliest[mid], mid, earliest[mid]),
                )
        conn.commit()
        _emit(f"  {mb_name}: {len(lowered)}/{len(msg_ids_by_uid)} dated")

    # Against the value read, not rowcount: a later mailbox can move a row
    # back to where it started, which two UPDATEs would count as a change.
    updated = sum(1 for mid, when in earliest.items() if original[mid] != when)
    return BackfillResult(
        scanned=len(scanned),
        updated=updated,
        missing=len(scanned - answered),
        unusable=len(answered - earliest.keys()),
        skipped_mailboxes=tuple(skipped),
    )


# --- folder filtering --------------------------------------------------------


def folders_to_sync(
    folders: Iterable[tuple],
    *,
    allow: list[str] | None,
    deny: list[str] | None,
    deny_flags: list[str] | None = None,
) -> list[tuple[str, str | None, list[str]]]:
    """Filter the IMAP LIST response into a set of folders we should sync.

    - `\\Noselect` folders are always excluded (they can't be SELECTed).
    - `allow` (if non-empty) restricts to exactly the named folders.
    - `deny` excludes folders by exact name (case-sensitive).
    - `deny_flags` excludes folders that carry any of these IMAP special-use
      flags (RFC 6154). Robust to provider locale: e.g. Gmail Trash is
      "[Gmail]/Bin" on en-AU but always carries `\\Trash`.
    """
    out: list[tuple[str, str | None, list[str]]] = []
    deny_set = set(deny or [])
    allow_set = set(allow or [])
    deny_flag_set = set(deny_flags or [])
    for entry in folders:
        flags_raw, delimiter, name = entry
        flag_strs = [
            f.decode() if isinstance(f, (bytes, bytearray)) else str(f)
            for f in (flags_raw or ())
        ]
        if "\\Noselect" in flag_strs:
            continue
        if deny_flag_set and any(f in deny_flag_set for f in flag_strs):
            continue
        if allow_set and name not in allow_set:
            continue
        if name in deny_set:
            continue
        delim = (
            delimiter.decode() if isinstance(delimiter, (bytes, bytearray)) else delimiter
        )
        out.append((name, delim, flag_strs))
    return out


# --- sync core ---------------------------------------------------------------


def _decode_flags(flags) -> list[str]:
    if not flags:
        return []
    return [
        f.decode() if isinstance(f, (bytes, bytearray)) else str(f) for f in flags
    ]


def _filter_new_uids(uids: list[int], known_uidnext: int | None) -> list[int]:
    if known_uidnext is None:
        return sorted(uids)
    return sorted(u for u in uids if u >= known_uidnext)


def _uid_still_on_server(imap: ImapLike, uid: int, mailbox_name: str) -> bool:
    """Whether `uid` is still in the selected mailbox (#222A).

    Called only after a FETCH returned no ``BODY[]``, to tell a message expunged
    between SEARCH and FETCH from a transient server hiccup. The closed-range
    form ``UID n:n`` is used rather than a bare UID: both are valid IMAP, and
    the closed form cannot be misread as an open range.

    A failing probe answers **True** — assuming "still there" costs one re-fetch
    next run, while assuming "gone" silently drops a real message.
    """
    try:
        return bool(imap.search(["UID", f"{uid}:{uid}"]))
    except Exception:
        log.warning(
            "UID %s in %s: existence probe failed; assuming transient",
            uid, mailbox_name, exc_info=True,
        )
        return True


def sync_mailbox(
    conn: psycopg.Connection,
    imap: ImapLike,
    *,
    account_id: int,
    mailbox: MailboxRow,
    attachments_root: Path,
    should_stop: Callable[[], bool] | None,
    max_messages: int | None = None,
    progress: Callable[[str], None] | None = None,
    max_body_fetch_hold_s: float = DEFAULT_MAX_BODY_FETCH_HOLD_S,
) -> int:
    """Sync a single mailbox. Returns number of newly inserted messages.

    If `max_messages` is set, fetch at most that many UIDs in this run. The
    mailbox's `uidnext` checkpoint advances to the highest UID processed, so
    the next run resumes where this one stopped.

    `should_stop` is asked before each batch, when everything done so far is
    checkpointed; True ends the pass there (#479). It has no default because
    a worker that forgot it would be deaf to a stop, silently. None is for a
    caller that has no stop event, such as the one-shot CLI.
    """

    def _emit(msg: str) -> None:
        if progress is not None:
            progress(msg)

    status = imap.select_folder(mailbox.name)
    server_uidvalidity = int(status.get(b"UIDVALIDITY") or status.get("UIDVALIDITY") or 0)
    server_uidnext = int(status.get(b"UIDNEXT") or status.get("UIDNEXT") or 0)

    full_sync = mailbox.uidvalidity != server_uidvalidity
    if full_sync and mailbox.uidvalidity is not None:
        log.info(
            "uidvalidity changed for mailbox %s (%s -> %s); resyncing",
            mailbox.name, mailbox.uidvalidity, server_uidvalidity,
        )
        clear_mailbox_labels(conn, mailbox.id)
        # The UID space is being renumbered, so hold history keyed on the old
        # UIDs would attach to unrelated new messages — one near its expiry
        # could make sync give up on a new message on its very first sighting.
        clear_mailbox_holds(conn, mailbox.id)
        conn.commit()

    last = 1 if full_sync else (mailbox.uidnext or 1)
    candidate: list[int] = []
    for spec in uid_search_specs(last, server_uidnext, window=UID_SEARCH_WINDOW):
        candidate.extend(imap.search(["UID", spec]))
    # The final "lo:*" window always returns at least one UID (the highest),
    # even if none is >= lo: set() drops its echo of a UID an earlier window
    # found, and the filter drops one below `last`.
    uids = _filter_new_uids(sorted(set(candidate)), last)

    total_candidates = len(uids)
    if max_messages is not None and total_candidates > max_messages:
        uids = uids[:max_messages]

    _emit(
        f"  {mailbox.name}: {len(uids)} of {total_candidates} candidate UID(s) "
        f"this run"
    )

    if not uids:
        update_mailbox_progress(
            conn,
            mailbox_id=mailbox.id,
            uidvalidity=server_uidvalidity,
            uidnext=server_uidnext or last,
            last_sync_at=datetime.now().astimezone(),
        )
        conn.commit()
        return 0

    inserted = 0
    skipped = 0
    seen = 0
    # From `last`, not the stored uidnext: after a UIDVALIDITY change that one
    # belongs to the old numbering, and a checkpoint at it would skip mail.
    highest_seen = last - 1
    naive_date_reported = False  # one line per pass: if one is naive, all are
    # Lowest UID whose body we could not fetch but which is still on the server
    # (#222A). It clamps this run's resume point so the next run re-fetches it.
    hold_at: int | None = None
    # Whether this run has already established that the server is returning
    # empty bodies for messages that are still present. Tracked separately from
    # `hold_at`, which only records the *clamp* — on the run where every held
    # UID has finally expired, `hold_at` stays None and using it as the guard
    # would re-probe the entire tail one UID at a time.
    server_emptying_bodies = False
    # Read once per run: the common path (a message that fetches fine and has
    # no hold history) then costs no per-message query to clear.
    held_attempts = load_attempts(conn, mailbox.id)
    # The *server* clock, so it is comparable to `first_seen_at`, which Postgres
    # stamped. Read once per run — a run is short next to any sane hold window.
    now = db_now(conn)
    for chunk in _batches(uids, BATCH_SIZE):
        if should_stop is not None and should_stop():
            log.info(
                "stop requested: leaving %s after %d of %d message(s); the next "
                "run resumes at the checkpoint", mailbox.name, seen, len(uids),
            )
            break
        fetched = imap.fetch(chunk, [b"BODY.PEEK[]", b"FLAGS", b"INTERNALDATE"])
        for uid in chunk:
            data = fetched.get(uid) or fetched.get(int(uid)) or {}
            raw = data.get(b"BODY[]") or data.get("BODY[]")
            if not raw:
                # An empty BODY[] is either a message expunged between our
                # SEARCH and this FETCH (nothing to recover — advance past it,
                # or the watermark would pin forever) or a transient server
                # hiccup (must not be silently lost). One targeted probe tells
                # them apart.
                # Once the run knows the server is emptying bodies for present
                # messages, the probe's answer cannot change what we do — and
                # skipping it matters: whatever empties one BODY[] tends to empty
                # the whole tail, and each probe is a round trip bounded only by
                # `imap_timeout_s` against an already-sick server, while the
                # worker holds its pool connection and does not check the stop
                # event until the batch ends.
                if server_emptying_bodies or _uid_still_on_server(imap, uid, mailbox.name):
                    server_emptying_bodies = True
                    # "Still present" is not "will ever be fetchable" — a
                    # zero-length message or a corrupt store entry stays present
                    # forever — so the hold is bounded in time.
                    hold = record_attempt(conn, mailbox_id=mailbox.id, uid=int(uid))
                    if hold_expired(hold.first_seen_at, now, max_body_fetch_hold_s):
                        log.warning(
                            "UID %s in %s has returned no body since %s "
                            "(%s attempts); giving up and advancing past it",
                            uid, mailbox.name, hold.first_seen_at, hold.attempt_count,
                        )
                        # The row is deliberately NOT cleared here — it becomes
                        # the tombstone (#239). Two reasons it must persist:
                        # a lower UID holding the watermark keeps this one
                        # reachable, so deleting its history would hand it a
                        # fresh window on the next pass and silently undo the
                        # give-up; and it is the only queryable record that this
                        # message was permanently lost, which
                        # `list-failed-fetches` / `retry-failed-fetches` act on.
                        # `mark_gave_up` never restamps, so re-sightings stay
                        # expired; a recovered fetch clears it via the
                        # `held_attempts` path.
                        mark_gave_up(conn, mailbox_id=mailbox.id, uid=int(uid))
                        highest_seen = max(highest_seen, int(uid))
                    else:
                        log.warning(
                            "UID %s in %s returned no body but is still present "
                            "(attempt %s since %s); holding resume point for the "
                            "next run",
                            uid, mailbox.name, hold.attempt_count, hold.first_seen_at,
                        )
                        held_attempts[int(uid)] = hold
                        hold_at = int(uid) if hold_at is None else min(hold_at, int(uid))
                else:
                    log.info(
                        "UID %s in %s was expunged before fetch; skipping",
                        uid, mailbox.name,
                    )
                    highest_seen = max(highest_seen, int(uid))
                seen += 1
                continue

            if int(uid) in held_attempts:
                # Recovered: the window measures a *continuous* outage.
                clear_attempts(conn, mailbox_id=mailbox.id, uid=int(uid))
                held_attempts.pop(int(uid), None)

            flags_list = _decode_flags(data.get(b"FLAGS") or data.get("FLAGS"))
            internal_date_raw = data.get(b"INTERNALDATE") or data.get("INTERNALDATE")
            internal_date = aware_internal_date(internal_date_raw)
            if internal_date is None and isinstance(internal_date_raw, datetime) \
                    and not naive_date_reported:
                log.warning(
                    "naive INTERNALDATE for UID %s in %s; storing NULL rather "
                    "than guessing a zone (#415)", uid, mailbox.name,
                )
                naive_date_reported = True
            # Per-message SAVEPOINT — a single poison-pill row (e.g. an
            # unexpected encoding the parser/DB chokes on) only loses itself,
            # not the surrounding 49 messages' worth of work. On failure we
            # persist the raw bytes to failed_messages so `localmail
            # retry-failed` can re-attempt after a fix without re-fetching
            # from IMAP.
            with conn.cursor() as cur:
                cur.execute("SAVEPOINT msg")
            try:
                _, did_insert = process_one_message(
                    conn,
                    account_id=account_id,
                    mailbox_id=mailbox.id,
                    uid=int(uid),
                    raw=raw,
                    flags=flags_list,
                    attachments_root=attachments_root,
                    internal_date=internal_date,
                )
                with conn.cursor() as cur:
                    cur.execute("RELEASE SAVEPOINT msg")
                if did_insert:
                    inserted += 1
            except Exception as exc:
                with conn.cursor() as cur:
                    cur.execute("ROLLBACK TO SAVEPOINT msg")
                    cur.execute("RELEASE SAVEPOINT msg")
                if isinstance(exc, DB_CONTENTION_ERRORS):
                    # Waiting on the sibling thread's uncommitted batch is not
                    # the message's fault: abort the pass, which resumes from
                    # the last committed checkpoint (#414).
                    raise
                log.exception(
                    "poison-pill UID %s in %s/%s; recording it in failed_messages",
                    uid, account_id, mailbox.name,
                )
                record_failed_message(
                    conn,
                    account_id=account_id,
                    mailbox_id=mailbox.id,
                    uid=int(uid),
                    raw=raw,
                    exc=exc,
                )
                skipped += 1

            highest_seen = max(highest_seen, int(uid))
            seen += 1

        resume_at = checkpoint_uidnext(highest_seen, hold_at)
        update_mailbox_progress(
            conn,
            mailbox_id=mailbox.id,
            uidvalidity=server_uidvalidity,
            uidnext=resume_at,
            last_sync_at=datetime.now().astimezone(),
        )
        # Hold history below the resume point is dead — sync will never look at
        # those UIDs again, so nothing would ever clear or expire it. This is
        # also the *only* collector for given-up rows (the expired branch above
        # leaves them in place so expiry stays sticky), and it likewise catches
        # UIDs that were really expunged but got recorded as held anyway,
        # because the probe is skipped once the run knows the server is
        # emptying bodies.
        reclaim_below(conn, mailbox_id=mailbox.id, uid=resume_at)
        conn.commit()
        suffix = f", {skipped} skipped" if skipped else ""
        _emit(
            f"  {mailbox.name}: {seen}/{len(uids)} processed, "
            f"+{inserted} new{suffix}"
        )

    return inserted


def sync_account(
    conn: psycopg.Connection,
    imap: ImapLike,
    *,
    account: AccountConfig,
    account_id: int,
    attachments_root: Path,
    max_messages: int | None = None,
    progress: Callable[[str], None] | None = None,
    max_body_fetch_hold_s: float = DEFAULT_MAX_BODY_FETCH_HOLD_S,
) -> dict[str, int]:
    """Sync every mailbox of an account. Returns {mailbox_name: inserted}.

    The caller resolves `account_id` from the DB (the DB is canonical for
    accounts — Sub-plan 2A.2d). This function never creates the account row.
    """
    folders = imap.list_folders()
    selectable = folders_to_sync(
        folders,
        allow=account.folder_allow,
        deny=account.folder_deny,
        deny_flags=account.folder_deny_flags,
    )

    results: dict[str, int] = {}
    for name, delimiter, flags in selectable:
        mailbox = upsert_mailbox(
            conn,
            account_id=account_id,
            name=name,
            delimiter=delimiter,
            flags=flags,
        )
        conn.commit()
        results[name] = sync_mailbox(
            conn,
            imap,
            account_id=account_id,
            mailbox=mailbox,
            attachments_root=attachments_root,
            should_stop=None,
            max_messages=max_messages,
            progress=progress,
            max_body_fetch_hold_s=max_body_fetch_hold_s,
        )
    return results


def _batches(items: list[int], size: int) -> Iterable[list[int]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]
