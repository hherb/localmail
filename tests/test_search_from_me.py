# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Search marks mail the user sent, and can filter on it (#493).

Every test runs on both retrieval paths: ``""`` takes the date walk and
``"invoice"`` the ranked pool, the two places a hit is built.
"""
from __future__ import annotations

from datetime import datetime, timezone

import psycopg
import pytest

from localmail.api.search import run_search
from localmail.config import SearchConfig
from localmail.db import open_pool
from localmail.search.arms import _filter_sql
from localmail.search.embed_worker import run_embed_worker_once
from localmail.search.pool_entry import PoolEntry
from localmail.search.query import SearchFilters, parse_query
from localmail.search.searcher import Searcher, SearchResult, _my_addresses
from tests._resolved_query import resolved

#: key -> (account it is stored in, sender). ``mine`` and ``second`` are the
#: caller's accounts, ``theirs`` another user's.
_MAIL: dict[str, tuple[str, str | None]] = {
    "sent": ("mine", "me@example.org"),
    "sent-shouting": ("mine", "ME@EXAMPLE.ORG"),
    "received": ("mine", "vendor@shop.example"),
    "from-second": ("mine", "second@example.org"),
    "from-theirs": ("mine", "them@example.org"),
    "anonymous": ("mine", None),
    "to-second": ("second", "me@example.org"),
    "second-received": ("second", "vendor@shop.example"),
}
_ADDRESSES = {"mine": "me@example.org", "second": "Second@Example.org",
              "theirs": "them@example.org"}

#: Which messages are from me when the caller is granted ``mine`` + ``second``.
_MINE_AND_SECOND = {"sent", "sent-shouting", "from-second", "to-second"}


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


def _seed(conn: psycopg.Connection) -> tuple[dict[str, int], dict[str, int]]:
    accounts: dict[str, int] = {}
    ids: dict[str, int] = {}
    with conn.cursor() as cur:
        for name, address in _ADDRESSES.items():
            cur.execute(
                "INSERT INTO accounts (name, email_address, imap_host, auth_method)"
                " VALUES (%s, %s, 'h', 'password') RETURNING id", (name, address))
            row = cur.fetchone()
            assert row is not None
            accounts[name] = int(row[0])
        for i, (key, (account, sender)) in enumerate(_MAIL.items(), start=1):
            cur.execute(
                "INSERT INTO messages (account_id, message_id, raw_sha256, subject,"
                " from_addr, body_text, headers, raw_bytes, size_bytes, internal_date)"
                " VALUES (%s, %s, %s, %s, %s, %s, '{}'::jsonb, 'r', 1, %s)"
                " RETURNING id",
                (accounts[account], f"<{key}>", bytes([i]) * 32, f"invoice {key}",
                 sender, f"invoice {key} details",
                 datetime(2026, 3, i, tzinfo=timezone.utc)))
            row = cur.fetchone()
            assert row is not None
            ids[key] = int(row[0])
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
    try:
        yield searcher, accounts, ids
    finally:
        pool.close()


def _keys(ids: dict[str, int], message_ids) -> set[str]:
    by_id = {v: k for k, v in ids.items()}
    return {by_id[int(m)] for m in message_ids}


PATHS = pytest.mark.parametrize("free_text", ["", "invoice"])


@PATHS
def test_a_hit_says_whether_the_user_sent_it(archive, free_text) -> None:
    searcher, accounts, ids = archive
    page = searcher.search(
        free_text, allowed_account_ids=[accounts["mine"], accounts["second"]])
    assert len(page.results) == len(_MAIL)
    assert _keys(ids, (r.message_id for r in page.results if r.from_me)) == _MINE_AND_SECOND


@PATHS
def test_only_the_callers_own_accounts_are_me(archive, free_text) -> None:
    """A caller granted one account is told nothing about the others: mail
    from another account's address is not marked, though it is listed."""
    searcher, accounts, ids = archive
    page = searcher.search(free_text, allowed_account_ids=[accounts["mine"]])
    in_mine = {k for k, (account, _) in _MAIL.items() if account == "mine"}
    assert _keys(ids, (r.message_id for r in page.results)) == in_mine
    assert _keys(ids, (r.message_id for r in page.results if r.from_me)) == {
        "sent", "sent-shouting"}


@PATHS
def test_without_an_access_list_every_account_is_me(archive, free_text) -> None:
    searcher, _, ids = archive
    page = searcher.search(free_text, allowed_account_ids=None)
    assert _keys(ids, (r.message_id for r in page.results if r.from_me)) == (
        _MINE_AND_SECOND | {"from-theirs"})


@PATHS
@pytest.mark.parametrize("wanted", [True, False])
def test_the_filter_keeps_exactly_the_marked_hits(archive, free_text, wanted) -> None:
    searcher, accounts, ids = archive
    page = searcher.search(
        f"{free_text} from_me:{str(wanted).lower()}",
        allowed_account_ids=[accounts["mine"], accounts["second"]])
    expected = _MINE_AND_SECOND if wanted else set(_MAIL) - _MINE_AND_SECOND
    assert _keys(ids, (r.message_id for r in page.results)) == expected
    assert {r.from_me for r in page.results} == {wanted}


@pytest.mark.parametrize("sort_order", ["desc", "asc"])
@pytest.mark.parametrize("wanted", [True, False])
def test_the_filter_holds_across_date_cursor_pages(archive, sort_order, wanted) -> None:
    searcher, accounts, ids = archive
    allowed = [accounts["mine"], accounts["second"]]
    seen: list[int] = []
    cursor = None
    for _ in range(len(_MAIL) + 1):
        page = searcher.search(
            f"invoice from_me:{str(wanted).lower()}", sort="date",
            sort_order=None if cursor is not None else sort_order,
            page_size=1, keyset_cursor=cursor, allowed_account_ids=allowed)
        seen += [r.message_id for r in page.results]
        assert all(r.from_me is wanted for r in page.results)
        cursor = page.next_keyset
        if cursor is None:
            break
    expected = _MINE_AND_SECOND if wanted else set(_MAIL) - _MINE_AND_SECOND
    assert len(seen) == len(set(seen)) == len(expected)
    assert _keys(ids, seen) == expected


def test_the_filter_holds_across_ranked_pages_and_a_grown_pool(archive) -> None:
    """Continuation pages come from the cached pool and a grown pool
    re-retrieves with the cached query, so both must still carry the "me"
    addresses resolved on page 1."""
    searcher, accounts, ids = archive
    allowed = [accounts["mine"], accounts["second"]]
    first = searcher.search("invoice from_me:true", page_size=2,
                            candidates_per_arm=2, rerank_pool_size=2,
                            allowed_account_ids=allowed, user_id=7)
    assert first.search_token is not None
    seen = [r for r in first.results]
    grown = searcher.grow_pool(first.search_token, 50, page=2, user_id=7)
    seen += grown.results
    if grown.has_more_in_pool:
        seen += searcher.continue_page(first.search_token, 3, user_id=7).results
    assert all(r.from_me for r in seen)
    assert _keys(ids, (r.message_id for r in seen)) == _MINE_AND_SECOND
    assert len(seen) == len(_MINE_AND_SECOND)


@PATHS
def test_run_search_puts_the_flag_on_the_wire_and_honours_the_filter(
    archive, free_text,
) -> None:
    searcher, accounts, ids = archive
    allowed = [accounts["mine"], accounts["second"]]

    def flags(filters: dict) -> dict[str, bool]:
        page = run_search(searcher=searcher, free_text=free_text, filters=filters,
                          limit=50, allowed_account_ids=allowed, user_id=1)
        return {h["message_id"]: h["from_me"] for h in page["results"]}

    everything = flags({})
    assert _keys(ids, (m for m, mine in everything.items() if mine)) == _MINE_AND_SECOND
    assert set(flags({"from_me": True})) == {m for m, mine in everything.items() if mine}
    assert set(flags({"from_me": False})) == {
        m for m, mine in everything.items() if not mine}


def test_the_field_can_be_projected(archive) -> None:
    searcher, accounts, ids = archive
    page = run_search(searcher=searcher, free_text="", filters={"from_me": True},
                      limit=50, allowed_account_ids=[accounts["mine"]], user_id=1,
                      fields=["message_id", "from_me"])
    assert page["results"]
    assert all(set(h) == {"message_id", "from_me"} and h["from_me"] is True
               for h in page["results"])


# --- construction rules ------------------------------------------------------

def test_a_hit_cannot_be_built_without_the_flag() -> None:
    """Defaultless, like ``has_attachments``: no construction site can report
    ``False`` by forgetting it."""
    with pytest.raises(TypeError, match="from_me"):
        SearchResult(  # type: ignore[call-arg]
            message_id=1, account_id=1, rank=1, score=0.5, rrf_score=0.5,
            subject="s", from_addr="a@b", from_name="A",
            date_sent=None, internal_date=None, snippet="",
            snippet_source="body", attachment_filename=None,
            has_attachments=False, matched_chunk_id=None,
            matched_chunk_table="message_chunks")


@pytest.mark.parametrize("wanted", [True, False])
def test_the_filter_refuses_to_run_without_the_me_addresses(wanted) -> None:
    """A direct caller of the arms that sets the filter and never resolved
    whose addresses are "me" must not get an unfiltered answer (#364)."""
    with pytest.raises(RuntimeError, match="my_addresses"):
        _filter_sql(SearchFilters(from_me=wanted))


def test_unresolved_addresses_are_not_read_as_nobody() -> None:
    """Read as an empty set, every hit would say ``from_me: false``, which
    looks like an answer."""
    with pytest.raises(RuntimeError, match="my_addresses is unresolved"):
        _my_addresses(parse_query("invoice"))
    assert _my_addresses(resolved(parse_query("invoice"), ("me@x",))) == ("me@x",)


def test_growing_a_pool_whose_query_was_never_resolved_fails_loudly(archive) -> None:
    """``grow_pool`` hydrates new rows from the cached query. A pool writer
    that cached an unresolved one must fail there, not mark nothing."""
    searcher, _, _ = archive
    searcher._cache.put("tok-unresolved", PoolEntry(
        parsed=parse_query("invoice"), hydrated=[], scores=[],
        page_size=5, candidates_per_arm=2, rerank_pool_size=20,
        user_id=1, sort="rank", sort_order="desc",
        first_page=1, excluded_ids=frozenset(),
    ))
    with pytest.raises(RuntimeError, match="my_addresses is unresolved"):
        searcher.grow_pool("tok-unresolved", 8, page=1, user_id=1)


def test_the_filter_sql_takes_the_resolved_addresses() -> None:
    sql, params = _filter_sql(
        SearchFilters(from_me=True, my_addresses=("me@example.org",)))
    assert "NOT" not in sql and params == [["me@example.org"]]
    sql, params = _filter_sql(
        SearchFilters(from_me=False, my_addresses=("me@example.org",)))
    assert " AND NOT " in sql and params == [["me@example.org"]]


def test_no_filter_adds_no_clause() -> None:
    assert _filter_sql(parse_query("invoice").filters) == ("", [])
