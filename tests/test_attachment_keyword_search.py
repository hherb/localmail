# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""#475: a word that occurs only in an attachment's text finds its message
by keyword, and ``-word`` excludes on it."""

from __future__ import annotations

import pytest

from localmail.api.search import run_search
from localmail.config import SearchConfig
from localmail.db import open_pool
from localmail.search.embed_worker import run_embed_worker_once
from localmail.search.searcher import Searcher
from tests._attachment_text_corpus import (
    ISSUE_CODE, ISSUE_WORD, FakeEmbeddings, seed_document, seed_issue_archive,
    seed_message,
)


@pytest.fixture
def archive(db_dsn, db_conn):
    ids = seed_issue_archive(db_conn)
    cfg = SearchConfig()
    run_embed_worker_once(db_conn, cfg, FakeEmbeddings())
    pool = open_pool(db_dsn)
    try:
        yield Searcher(pool=pool, cfg=cfg, embeddings=FakeEmbeddings(),
                       reranker=None, rewriter=None), ids
    finally:
        pool.close()


def _search(searcher, ids, query, *, acl=None, **kw):
    acl = [ids["acct_a"], ids["acct_b"]] if acl is None else acl
    return run_search(searcher=searcher, free_text=query, filters={},
                      limit=kw.pop("limit", 50), allowed_account_ids=acl,
                      user_id=1, **kw)


def _found(searcher, ids, query, **kw) -> list[int]:
    return [int(r["message_id"])
            for r in _search(searcher, ids, query, **kw)["results"]]


# --- the date-sorted (exact match) search --------------------------------

def test_a_word_only_in_a_pdf_finds_its_message_by_date(archive) -> None:
    # The issue's first acceptance line.
    searcher, ids = archive
    assert _found(searcher, ids, ISSUE_WORD, sort="date") == [ids["timber"]]


def test_required_words_may_sit_in_different_chunks_of_one_document(
    archive,
) -> None:
    searcher, ids = archive
    # `far` holds them four chunks apart. Not `two_attachments` (one word
    # per document) and not `body_and_attachment` (one in the body): the
    # match is per document.
    assert _found(searcher, ids, "alpha omega", sort="date") == [ids["far"]]


def test_a_shared_document_matches_every_message_carrying_it(archive) -> None:
    searcher, ids = archive
    assert set(_found(searcher, ids, "zanzibar", sort="date")) == {
        ids["shared1"], ids["shared2"], ids["shared3"]}


def test_a_shared_document_surfaces_only_granted_messages(archive) -> None:
    searcher, ids = archive
    assert set(_found(searcher, ids, "zanzibar", sort="date",
                      acl=[ids["acct_a"]])) == {ids["shared1"], ids["shared2"]}
    assert _found(searcher, ids, "zanzibar", sort="date",
                  acl=[ids["acct_b"]]) == [ids["shared3"]]


def test_an_excluded_word_in_an_attachment_excludes_its_message(
    archive,
) -> None:
    searcher, ids = archive
    assert set(_found(searcher, ids, "invoice", sort="date")) == {
        ids["invoice_secret"], ids["invoice_plain"]}
    assert _found(searcher, ids, "invoice -kryptonite", sort="date") == [
        ids["invoice_plain"]]


def test_a_pure_negation_reads_attachment_text_too(archive) -> None:
    searcher, ids = archive
    found = _found(searcher, ids, "-kryptonite")
    assert ids["invoice_secret"] not in found
    assert ids["invoice_plain"] in found and ids["timber"] in found


@pytest.mark.parametrize("query", ["-nosuchword", "..."])
def test_a_query_with_no_positive_term_gains_no_attachment_match(
    archive, query: str,
) -> None:
    # Nothing a document could be required to hold: the whole archive, as
    # before, and no statement raises.
    searcher, ids = archive
    everything = {v for k, v in ids.items() if not k.startswith("acct_")}
    assert set(_found(searcher, ids, query)) == everything


def test_a_chunk_is_found_before_it_is_embedded(archive, db_conn) -> None:
    searcher, ids = archive
    late = seed_document(db_conn, "late", ["a freshly extracted wombat memo"])
    mid = seed_message(db_conn, ids["acct_a"], "late", day=40,
                       attachments=[("memo.pdf", late)])
    db_conn.commit()
    with db_conn.cursor() as cur:
        cur.execute("SELECT embedding_v1 IS NULL FROM attachment_chunks"
                    " WHERE sha256 = %s", (late,))
        assert cur.fetchone() == (True,)
    assert _found(searcher, ids, "wombat", sort="date") == [mid]


def test_paging_an_attachment_match_serves_each_message_once(archive) -> None:
    searcher, ids = archive
    seen: list[int] = []
    cursor = None
    for _ in range(5):
        out = _search(searcher, ids, "zanzibar", sort="date", limit=1,
                      cursor=cursor)
        seen += [int(r["message_id"]) for r in out["results"]]
        cursor = out["next_cursor"]
        if cursor is None:
            break
    # Newest first.
    assert seen == [ids["shared3"], ids["shared2"], ids["shared1"]]


# --- the ranked search ----------------------------------------------------

def test_a_code_only_in_a_pdf_ranks_its_message_first(archive) -> None:
    # The issue's second acceptance line.
    searcher, ids = archive
    out = _search(searcher, ids, ISSUE_CODE)
    assert out["sort_applied"] == "rank"
    top = out["results"][0]
    assert int(top["message_id"]) == ids["code"]
    assert top["matched_arms"] == ["attachment_chunks"]
    assert ISSUE_CODE in top["snippet_html"]


def test_a_ranked_attachment_hit_names_its_file(archive) -> None:
    searcher, ids = archive
    out = _search(searcher, ids, ISSUE_CODE,
                  fields=["message_id", "attachment_filename"])
    assert out["results"][0] == {"message_id": str(ids["code"]),
                                 "attachment_filename": "booking.pdf"}


def test_a_ranked_search_respects_the_acl_for_a_shared_document(
    archive,
) -> None:
    searcher, ids = archive
    found = _found(searcher, ids, "zanzibar", acl=[ids["acct_b"]])
    assert found[0] == ids["shared3"]
    assert ids["shared1"] not in found and ids["shared2"] not in found


def test_a_ranked_search_drops_an_excluded_attachment_word(archive) -> None:
    searcher, ids = archive
    assert ids["invoice_secret"] in _found(searcher, ids, "invoice")
    assert ids["invoice_secret"] not in _found(
        searcher, ids, "invoice -kryptonite")


# --- a long query (review of #477) ----------------------------------------

@pytest.mark.parametrize("sort", ["date", "rank"])
def test_a_pasted_page_finds_the_document_it_came_from(
    archive, db_conn, sort: str,
) -> None:
    # One nested lookup per word made Postgres refuse a query of about 720
    # words ("memory exhausted"), which no layer mapped: a 500.
    searcher, ids = archive
    words = [f"page{i:04d}" for i in range(900)]
    page = seed_document(db_conn, "page", {
        0: " ".join(words[:300]), 1: " ".join(words[300:600]),
        4: " ".join(words[600:])})
    carrier = seed_message(db_conn, ids["acct_a"], "page", day=40,
                           attachments=[("page.pdf", page)])
    db_conn.commit()
    found = _found(searcher, ids, " ".join(words), sort=sort)
    if sort == "date":
        assert found == [carrier]
    else:
        assert carrier in found
