# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Seeding helpers for the attachment keyword search tests (#475).

Rows are inserted directly: these tests are about what the search reads,
not about extraction or chunking, so a "document" is whatever chunks a test
says it has.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

import psycopg

_BASE_DATE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def sha_of(label: str) -> bytes:
    return hashlib.sha256(label.encode()).digest()


def seed_account(conn: psycopg.Connection, name: str = "a") -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO accounts (name, email_address, imap_host, auth_method)"
            " VALUES (%s, %s, 'h', 'password') RETURNING id",
            (name, f"{name}@x"))
        row = cur.fetchone()
        assert row is not None
        return int(row[0])


def seed_document(
    conn: psycopg.Connection, label: str, chunks: list[str] | dict[int, str],
) -> bytes:
    """One blob with its extracted text and chunks; returns its sha256.

    ``chunks`` as a dict places each text at that ``chunk_idx``, for a
    document whose matching chunks are far apart.
    """
    sha = sha_of(label)
    placed = chunks if isinstance(chunks, dict) else dict(enumerate(chunks))
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO attachment_blobs (sha256, path, mime_type, size_bytes)"
            " VALUES (%s, %s, 'application/pdf', 10)", (sha, f"/blobs/{label}"))
        cur.execute(
            "INSERT INTO attachment_text (sha256, extractor, extracted_text)"
            " VALUES (%s, 'lightweight@1.0', %s)",
            (sha, "\n".join(placed.values())))
        for idx, text in placed.items():
            cur.execute(
                "INSERT INTO attachment_chunks (sha256, chunk_idx, text,"
                " token_count) VALUES (%s, %s, %s, 1)", (sha, idx, text))
    return sha


def seed_message(
    conn: psycopg.Connection, account_id: int, key: str, *,
    subject: str = "note", body: str = "see attached",
    attachments: list[tuple[str, bytes]] | None = None,
    day: int = 0, raw_attachments: str | None = None,
) -> int:
    """One message carrying ``attachments`` as ``(filename, sha256)`` pairs.

    ``day`` offsets its date, so a test controls the date order.
    ``raw_attachments`` replaces the column's JSON outright (malformed
    shapes).
    """
    column = raw_attachments if raw_attachments is not None else json.dumps(
        [{"filename": name, "sha256": sha.hex()}
         for name, sha in (attachments or [])])
    when = _BASE_DATE + timedelta(days=day)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO messages (account_id, message_id, raw_sha256, subject,"
            " body_text, headers, raw_bytes, size_bytes, attachments,"
            " date_sent, internal_date)"
            " VALUES (%s, %s, %s, %s, %s, '{}'::jsonb, 'r', 1, %s::jsonb, %s, %s)"
            " RETURNING id",
            (account_id, f"<{key}@{account_id}>", sha_of(f"{key}@{account_id}"),
             subject, body, column, when, when))
        row = cur.fetchone()
        assert row is not None
        return int(row[0])


class FakeEmbeddings:
    """A constant embedding: the vector arms then rank nothing apart, so a
    ranking assertion is about the lexical arms."""
    name = "s"
    model = "s"
    dimension = 768

    def embed_documents(self, texts):
        return [[1.0] * 768 for _ in texts]

    def embed_query(self, text):
        return [0.5] * 768

    def health_check(self):
        pass


#: Words chosen to occur nowhere else in the corpus.
ISSUE_WORD = "blackbutt"
ISSUE_CODE = "QX7-KLM"


def seed_issue_archive(conn: psycopg.Connection) -> dict[str, int]:
    """The #475 report's shape, plus the cases its design rules on.

    Returns ids by name; ``acct_a`` / ``acct_b`` are the two accounts.
    Messages are dated in insertion order (``day``), oldest first.
    """
    a, b = seed_account(conn, "a"), seed_account(conn, "b")
    ids: dict[str, int] = {"acct_a": a, "acct_b": b}
    timber = seed_document(conn, "timber", [
        "Decking quote for the back verandah",
        f"Species: {ISSUE_WORD}, 140 mm boards"])
    code = seed_document(conn, "code", [
        f"Booking reference {ISSUE_CODE} is confirmed"])
    far = seed_document(conn, "far", {0: "alpha is here", 3: "omega is there"})
    left = seed_document(conn, "left", ["alpha only"])
    right = seed_document(conn, "right", ["omega only"])
    shared = seed_document(conn, "shared", ["the quarterly zanzibar report"])
    secret = seed_document(conn, "secret", ["kryptonite price list"])

    def add(key: str, account: int, **kw) -> None:
        ids[key] = seed_message(conn, account, key, day=len(ids), **kw)

    # Fillers first, so a lexical hit never wins a tie by having the
    # lowest id.
    add("filler1", a, subject="Lunch", body="are you free on friday")
    add("filler2", a, subject="Minutes", body="minutes of the meeting")
    add("timber", a, attachments=[("quote.pdf", timber)])
    add("code", a, subject="Your trip", attachments=[("booking.pdf", code)])
    add("far", a, attachments=[("far.pdf", far)])
    add("two_attachments", a,
        attachments=[("left.pdf", left), ("right.pdf", right)])
    add("body_and_attachment", a, body="omega appears in the body",
        attachments=[("left-again.pdf", left)])
    add("shared1", a, attachments=[("report.pdf", shared)])
    add("shared2", a, attachments=[("report-copy.pdf", shared)])
    add("shared3", b, attachments=[("report.pdf", shared)])
    add("invoice_secret", a, subject="Invoice", body="invoice attached",
        attachments=[("prices.pdf", secret)])
    add("invoice_plain", a, subject="Invoice", body="invoice attached")
    conn.commit()
    return ids
