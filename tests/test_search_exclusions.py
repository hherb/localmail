# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""An exclusion returns exactly the mail its filter leaves out (#498).

The tests marked ``PATHS`` run on both retrieval paths: the date walk (no
free text) and the ranked pool.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import psycopg
import pytest

from localmail.config import SearchConfig
from localmail.db import open_pool
from localmail.search.embed_worker import run_embed_worker_once
from localmail.search.query import SearchFilters
from localmail.search.rewriter import RewriteResult
from localmail.search.searcher import Searcher
from localmail.search.text_filters import EXCLUDABLE_OPERATORS, MAX_EXCLUSIONS

#: key -> account, from_addr, from_name, to_addrs, subject, body_lang, file
#: name, folder. The ``bare`` row holds a NULL wherever the column takes one:
#: SQL's ``NOT NULL-comparison`` is NULL, which would drop it from both sides.
#: ``nameless`` is the same trap in one half of the sender's ``OR``.
_MAIL: dict[str, tuple] = {
    "alice": ("one", "alice@x.example", "Alice", ["me@x.example"],
              "invoice tax", "en", "report.pdf", "INBOX"),
    "bob": ("one", "bob@x.example", "Bob", ["alice@x.example"],
            "invoice rent", "de", "photo.jpg", "Trash"),
    "nameless": ("two", "carol@x.example", None, ["me@x.example"],
                 "invoice", "en", None, "Archive"),
    "bare": ("two", None, None, [], None, None, None, None),
}

#: For each operator a value and the messages the positive filter returns.
_CASES: dict[str, tuple[str, set[str]]] = {
    "from": ("ALICE", {"alice"}),
    "to": ("me@x", {"alice", "nameless"}),
    "subject": ("tax", {"alice"}),
    "label": ("trash", {"bob"}),
    "account": ("one", {"alice", "bob"}),
    "folder": ("INBOX", {"alice"}),
    "attachment_name": ("report", {"alice"}),
    "lang": ("en", {"alice", "nameless"}),
}

#: Values that only look like a match, so both forms must agree on the miss:
#: a folder and an account are named exactly, and no value is a pattern.
_NEAR_MISSES: list[tuple[str, str]] = [
    ("folder", "inbox"), ("account", "ONE"), ("label", "tras"),
    ("label", "tras_"), ("label", "%"), ("label", "INBO\\"),
    ("from", "al_ce"), ("from", "%"), ("to", "me%x"), ("subject", "t_x"),
    ("subject", "invoice\\"),
]


class _Embedder:
    name = "stub"
    model = "stub"
    dimension = 768

    def embed_documents(self, texts):
        return [[1.0 / (i + 1)] * 768 for i, _ in enumerate(texts)]

    def embed_query(self, t):
        return [0.5] * 768

    def health_check(self):
        pass


def _id(cur: psycopg.Cursor) -> int:
    row = cur.fetchone()
    assert row is not None
    return int(row[0])


def _seed(conn: psycopg.Connection) -> tuple[dict[str, int], dict[str, int]]:
    accounts: dict[str, int] = {}
    ids: dict[str, int] = {}
    with conn.cursor() as cur:
        for name in ("one", "two"):
            cur.execute(
                "INSERT INTO accounts (name, email_address, imap_host, auth_method)"
                " VALUES (%s, %s, 'h', 'password') RETURNING id",
                (name, f"{name}@x.example"))
            accounts[name] = _id(cur)
        for i, (key, (account, addr, sender, to, subject, lang, file, folder)) in (
                enumerate(_MAIL.items(), start=1)):
            attachments = [{"filename": file, "sha256": "ab" * 32}] if file else []
            cur.execute(
                "INSERT INTO messages (account_id, message_id, raw_sha256, subject,"
                " from_addr, from_name, to_addrs, body_text, body_lang, attachments,"
                " headers, raw_bytes, size_bytes, internal_date)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb,"
                " '{}'::jsonb, 'r', 1, %s) RETURNING id",
                (accounts[account], f"<{key}>", bytes([i]) * 32, subject, addr,
                 sender, to, f"quarterly {key} details", lang,
                 json.dumps(attachments),
                 datetime(2026, 3, i, tzinfo=timezone.utc)))
            ids[key] = _id(cur)
            if folder:
                cur.execute(
                    "INSERT INTO mailboxes (account_id, name) VALUES (%s, %s)"
                    " RETURNING id", (accounts[account], folder))
                cur.execute(
                    "INSERT INTO message_labels (message_id, mailbox_id, uid)"
                    " VALUES (%s, %s, %s)", (ids[key], _id(cur), i))
    conn.commit()
    return accounts, ids


@pytest.fixture
def archive(db_dsn, db_conn):
    accounts, ids = _seed(db_conn)
    cfg = SearchConfig()
    run_embed_worker_once(db_conn, cfg, _Embedder())
    pool = open_pool(db_dsn)
    searcher = Searcher(pool=pool, cfg=cfg, embeddings=_Embedder(),
                        reranker=None, rewriter=None)

    def find(query: str, allowed_account_ids: list[int] | None = None) -> set[str]:
        by_id = {v: k for k, v in ids.items()}
        page = searcher.search(query, page_size=50,
                               allowed_account_ids=allowed_account_ids)
        return {by_id[int(r.message_id)] for r in page.results}

    try:
        yield find, accounts
    finally:
        pool.close()


PATHS = pytest.mark.parametrize("text", ["", "quarterly "])


def test_every_excludable_operator_is_covered() -> None:
    assert set(_CASES) == EXCLUDABLE_OPERATORS


@PATHS
@pytest.mark.parametrize("op", sorted(_CASES))
def test_an_exclusion_is_the_complement_of_its_filter(archive, text, op) -> None:
    find, _ = archive
    value, kept = _CASES[op]
    assert find(f"{text}{op}:{value}") == kept
    assert find(f"{text}-{op}:{value}") == set(_MAIL) - kept


@PATHS
@pytest.mark.parametrize("op, value", _NEAR_MISSES)
def test_a_near_miss_matches_nothing_and_excludes_nothing(
        archive, text, op, value) -> None:
    find, _ = archive
    assert find(f"{text}{op}:{value}") == set()
    assert find(f"{text}-{op}:{value}") == set(_MAIL)


def test_the_pattern_characters_match_themselves(archive, db_conn) -> None:
    find, _ = archive
    literal = "100%_off\\now"
    db_conn.execute(
        "UPDATE messages SET subject = %s WHERE from_name = 'Bob'", (literal,))
    db_conn.commit()
    assert find(f"subject:{literal}") == {"bob"}
    assert find(f"-subject:{literal}") == set(_MAIL) - {"bob"}


@PATHS
def test_postgres_takes_a_query_at_the_bound(archive, text) -> None:
    find, _ = archive
    many = " ".join(f"-from:p{i}" for i in range(MAX_EXCLUSIONS - 1))
    assert find(f"{text}{many} -from:alice") == set(_MAIL) - {"alice"}


@PATHS
def test_several_exclusions_all_apply(archive, text) -> None:
    find, _ = archive
    assert find(f"{text}-from:alice -from:bob") == {"nameless", "bare"}
    assert find(f"{text}-from:alice -lang:de") == {"nameless", "bare"}


@PATHS
def test_an_exclusion_narrows_a_filter_on_the_same_field(archive, text) -> None:
    find, _ = archive
    assert find(f"{text}from:x.example -from:bob") == {"alice", "nameless"}


@PATHS
def test_an_exclusion_cannot_widen_the_access_list(archive, text) -> None:
    find, accounts = archive
    allowed = [accounts["one"]]
    assert find(f"{text}-from:alice", allowed_account_ids=allowed) == {"bob"}
    assert find(f"{text}-account:two", allowed_account_ids=allowed) == {
        "alice", "bob"}
    assert find(f"{text}-account:one", allowed_account_ids=allowed) == set()


@pytest.mark.parametrize("op, unknown, known", [
    ("account", "oen", "one"),
    ("folder", "inbox", "INBOX"),
    ("label", "tras_", "trash"),
])
def test_an_unknown_name_excludes_nothing_and_is_logged(
        archive, caplog, op, unknown, known) -> None:
    """The complement of "matches no rows"; the warning is what a typo gets."""
    find, _ = archive

    def warnings() -> list[str]:
        return [r.getMessage() for r in caplog.records
                if "excluding nothing" in r.getMessage()]

    with caplog.at_level(logging.WARNING, logger="localmail.search.searcher"):
        find(f"-{op}:{known}")
        assert warnings() == []
        assert find(f"-{op}:{unknown}") == set(_MAIL)
    assert len(warnings()) == 1
    assert op in warnings()[0] and unknown in warnings()[0]


def test_a_smart_rewrite_neither_sees_nor_loses_an_exclusion(
        db_dsn, db_conn) -> None:
    """Shown ``-from:alice``, the model could fill in ``from`` with alice."""
    _, ids = _seed(db_conn)
    cfg = SearchConfig()
    run_embed_worker_once(db_conn, cfg, _Embedder())
    seen: list[str] = []

    class _Rewriter:
        def rewrite(self, text):
            seen.append(text)
            return RewriteResult(rewritten_text="quarterly report",
                                 expansion_terms=[],
                                 extracted_filters=SearchFilters())

    pool = open_pool(db_dsn)
    try:
        page = Searcher(
            pool=pool, cfg=cfg, embeddings=_Embedder(), reranker=None,
            rewriter=_Rewriter(),
        ).search("quarterly -from:alice", smart=True, allowed_account_ids=None)
    finally:
        pool.close()
    assert seen == ["quarterly"]
    assert {int(r.message_id) for r in page.results} == {
        v for k, v in ids.items() if k != "alice"}


def test_excluding_a_language_nothing_was_detected_for_says_so(
        archive, db_conn, caplog) -> None:
    find, _ = archive
    db_conn.execute("UPDATE messages SET body_lang = NULL")
    db_conn.commit()
    with caplog.at_level(logging.WARNING, logger="localmail.search.searcher"):
        assert find("-lang:en") == set(_MAIL)
    messages = [r.getMessage() for r in caplog.records]
    assert any("lang-backfill" in m and "excludes nothing" in m for m in messages)
    assert not any("0 hits" in m for m in messages)


@pytest.mark.parametrize("sort_order", ["desc", "asc"])
def test_an_exclusion_holds_across_date_cursor_pages(
        db_dsn, db_conn, sort_order) -> None:
    _, ids = _seed(db_conn)
    pool = open_pool(db_dsn)
    searcher = Searcher(pool=pool, cfg=SearchConfig(), embeddings=None,
                        reranker=None, rewriter=None)
    try:
        seen: list[int] = []
        cursor = None
        for _ in range(len(_MAIL) + 1):
            page = searcher.search("-from:bob", page_size=1, sort="date",
                                   sort_order=sort_order, keyset_cursor=cursor,
                                   allowed_account_ids=None)
            seen += [int(r.message_id) for r in page.results]
            cursor = page.next_keyset
            if cursor is None:
                break
    finally:
        pool.close()
    assert sorted(seen) == sorted(v for k, v in ids.items() if k != "bob")
