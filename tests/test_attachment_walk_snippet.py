# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""#475: a date-sorted hit found only by an attachment's text says why.

The date walk returns no snippet. A message that matched through its PDF
alone would otherwise give no hint why it is in the results, so that one
kind of hit carries a snippet from its matching chunk. Every other
date-sorted hit keeps an empty one.
"""

from __future__ import annotations

import inspect
import json

import pytest

from localmail.api.search import run_search
from localmail.config import SearchConfig
from localmail.db import open_pool
from localmail.search import attachment_hits
from localmail.search.attachment_hits import fetch_attachment_only_matches
from localmail.search.embed_worker import run_embed_worker_once
from localmail.search.query import parse_query
from localmail.search.searcher import Searcher
from tests._attachment_text_corpus import (
    ISSUE_WORD, FakeEmbeddings, seed_document, seed_issue_archive,
    seed_message, sha_of,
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


_FIELDS = ["message_id", "snippet", "attachment_filename"]


def _hits(searcher, ids, query, **kw) -> dict[int, dict]:
    out = run_search(
        searcher=searcher, free_text=query, filters={},
        limit=kw.pop("limit", 50),
        allowed_account_ids=[ids["acct_a"], ids["acct_b"]], user_id=1,
        sort=kw.pop("sort", "date"), **kw)
    return {int(r["message_id"]): r for r in out["results"]}


def test_an_attachment_only_hit_carries_its_matching_text(archive) -> None:
    searcher, ids = archive
    hit = _hits(searcher, ids, ISSUE_WORD)[ids["timber"]]
    assert ISSUE_WORD in hit["snippet_html"]
    assert hit["matched_arms"] == ["attachment_chunks"]


def test_an_attachment_only_hit_names_the_file(archive) -> None:
    searcher, ids = archive
    hit = _hits(searcher, ids, ISSUE_WORD, fields=_FIELDS)[ids["timber"]]
    assert hit["attachment_filename"] == "quote.pdf"
    assert ISSUE_WORD in hit["snippet"]


def test_a_message_that_matches_in_itself_keeps_an_empty_snippet(
    archive, db_conn,
) -> None:
    searcher, ids = archive
    in_body = seed_message(db_conn, ids["acct_a"], "in_body", day=50,
                           body="notes on zanzibar")
    both = seed_message(db_conn, ids["acct_a"], "both", day=51,
                        body="the zanzibar file is attached",
                        attachments=[("report.pdf", sha_of("shared"))])
    db_conn.commit()
    hits = _hits(searcher, ids, "zanzibar", fields=[*_FIELDS, "matched_arms"])
    for mid in (in_body, both):
        assert hits[mid]["snippet"] == ""
        assert hits[mid]["attachment_filename"] is None
        assert hits[mid]["matched_arms"] == ["message"]
    # The attachment-only hit on the same page still gets its own.
    assert "zanzibar" in hits[ids["shared1"]]["snippet"]


def test_each_message_reports_its_own_name_for_a_shared_document(
    archive,
) -> None:
    searcher, ids = archive
    hits = _hits(searcher, ids, "zanzibar", fields=_FIELDS)
    assert hits[ids["shared1"]]["attachment_filename"] == "report.pdf"
    assert hits[ids["shared2"]]["attachment_filename"] == "report-copy.pdf"


def test_snippet_chars_sizes_the_walk_s_snippet(archive, db_conn) -> None:
    searcher, ids = archive
    long_doc = seed_document(db_conn, "long", [
        "lorem ipsum dolor " * 30 + "quokka" + " sit amet consectetur" * 30])
    mid = seed_message(db_conn, ids["acct_a"], "long", day=60,
                       attachments=[("long.pdf", long_doc)])
    db_conn.commit()
    narrow = _hits(searcher, ids, "quokka", fields=_FIELDS,
                   snippet_chars=20)[mid]["snippet"]
    # A cut window may gain an ellipsis at either end.
    assert "quokka" in narrow and len(narrow) <= 22
    default = _hits(searcher, ids, "quokka", fields=_FIELDS)[mid]["snippet"]
    width = SearchConfig().snippet_width_chars
    assert "quokka" in default and 22 < len(default) <= width + 2


def test_the_best_matching_document_supplies_the_snippet(
    archive, db_conn,
) -> None:
    searcher, ids = archive
    thin = seed_document(db_conn, "thin", ["one numbat"])
    dense = seed_document(db_conn, "dense", ["numbat numbat numbat numbat"])
    mid = seed_message(db_conn, ids["acct_a"], "two", day=61,
                       attachments=[("thin.pdf", thin), ("dense.pdf", dense)])
    db_conn.commit()
    hit = _hits(searcher, ids, "numbat", fields=_FIELDS)[mid]
    assert hit["attachment_filename"] == "dense.pdf"
    assert hit["snippet"] == "numbat numbat numbat numbat"


def test_every_page_of_the_walk_carries_snippets(archive) -> None:
    searcher, ids = archive
    cursor, snippets = None, []
    for _ in range(3):
        out = run_search(
            searcher=searcher, free_text="zanzibar", filters={}, limit=1,
            allowed_account_ids=[ids["acct_a"], ids["acct_b"]], user_id=1,
            sort="date", cursor=cursor, fields=["snippet"])
        snippets += [r["snippet"] for r in out["results"]]
        cursor = out["next_cursor"]
    assert len(snippets) == 3 and all("zanzibar" in s for s in snippets)


def test_malformed_sibling_entries_do_not_fail_the_page(archive, db_conn) -> None:
    searcher, ids = archive
    good = seed_document(db_conn, "good", ["a bilby sighting"])
    column = json.dumps([
        "x", {"sha256": "zz"}, {"sha256": 5}, None, [good.hex()],
        {"filename": 7, "sha256": good.hex()},
        {"filename": "second.pdf", "sha256": good.hex()},
    ])
    mid = seed_message(db_conn, ids["acct_a"], "messy", day=62,
                       raw_attachments=column)
    db_conn.commit()
    hit = _hits(searcher, ids, "bilby", fields=_FIELDS)[mid]
    assert "bilby" in hit["snippet"]
    # The first well-formed entry for that document; its name is not a
    # string, so it reads as no name.
    assert hit["attachment_filename"] is None


@pytest.mark.parametrize("column", ['{"a": 1}', '"x"', "5", "null", "[]"])
def test_a_malformed_attachments_column_yields_no_match(
    db_conn, column: str,
) -> None:
    ids = seed_issue_archive(db_conn)
    mid = seed_message(db_conn, ids["acct_a"], "odd", day=70,
                       raw_attachments=column)
    db_conn.commit()
    assert fetch_attachment_only_matches(
        db_conn, parse_query(ISSUE_WORD), [mid, ids["timber"]],
    ).keys() == {ids["timber"]}


def test_the_lookup_reports_the_chunk_and_skips_message_matches(
    db_conn,
) -> None:
    ids = seed_issue_archive(db_conn)
    matches = fetch_attachment_only_matches(
        db_conn, parse_query("alpha"),
        [ids["far"], ids["two_attachments"], ids["filler1"]])
    assert matches.keys() == {ids["far"], ids["two_attachments"]}
    assert matches[ids["far"]].text == "alpha is here"
    assert matches[ids["far"]].filename == "far.pdf"
    with db_conn.cursor() as cur:
        cur.execute("SELECT sha256 FROM attachment_chunks WHERE id = %s",
                    (matches[ids["two_attachments"]].chunk_id,))
        assert bytes(cur.fetchone()[0]) == sha_of("left")


@pytest.mark.parametrize("query, message_keys", [
    (ISSUE_WORD, []),            # no ids
    ("-kryptonite", ["timber"]),  # nothing a document could be required to hold
])
def test_the_lookup_needs_ids_and_a_positive_term(
    db_conn, query: str, message_keys: list[str],
) -> None:
    ids = seed_issue_archive(db_conn)

    class _NoQueries:
        def cursor(self):
            raise AssertionError("no statement should run")

    assert fetch_attachment_only_matches(
        _NoQueries(), parse_query(query), [ids[k] for k in message_keys]) == {}


@pytest.mark.parametrize("query, expected_calls", [
    ("", 0),                 # the archive walk has no text to explain
    ("nosuchwordatall", 0),  # an empty page has no hit to explain
    (ISSUE_WORD, 1),
])
def test_the_lookup_runs_only_for_a_text_walk_with_hits(
    archive, monkeypatch, query: str, expected_calls: int,
) -> None:
    searcher, ids = archive
    calls: list[list[int]] = []
    real = attachment_hits.fetch_attachment_only_matches

    def spy(conn, parsed, message_ids):
        calls.append(list(message_ids))
        return real(conn, parsed, message_ids)

    monkeypatch.setattr(attachment_hits, "fetch_attachment_only_matches", spy)
    _hits(searcher, ids, query)
    assert len(calls) == expected_calls


def test_the_ranked_path_is_not_given_a_second_snippet_source(
    archive, monkeypatch,
) -> None:
    searcher, ids = archive
    monkeypatch.setattr(
        attachment_hits, "fetch_attachment_only_matches",
        lambda *a, **k: pytest.fail("the ranked path hydrates its own chunks"))
    assert _hits(searcher, ids, ISSUE_WORD, sort="rank")


def test_the_walk_cannot_forget_its_snippet_width() -> None:
    # A default would serve the configured width to a caller who asked for
    # another, with nothing failing (the `_build_results` rule).
    parameter = inspect.signature(
        Searcher._date_keyset_search).parameters["snippet_width"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty
