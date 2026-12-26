# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""#475: the two lexical votes for attachment text — arm 1's attachment
half and arm 5 (``arm_bm25_attachment_chunks``)."""

from __future__ import annotations

import pytest

from localmail.config import SearchConfig
from localmail.search import searcher as searcher_module
from localmail.search.arm_attachment_text import (
    arm_bm25_attachment_chunks, attachment_chunks_arm_sql,
)
from localmail.search.arms import (
    arm_bm25_chunks, arm_bm25_messages, arm_vector_attachment_chunks,
    arm_vector_chunks,
)
from localmail.search.embed_worker import run_embed_worker_once
from localmail.search.query import parse_query
from tests._attachment_text_corpus import (
    ISSUE_CODE, FakeEmbeddings, seed_account, seed_document,
    seed_issue_archive, seed_message,
)

_CFG = SearchConfig()
_QVEC = [0.5] * 768


def _chunk_id(conn, sha: bytes, idx: int = 0) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM attachment_chunks WHERE sha256 = %s"
                    " AND chunk_idx = %s", (sha, idx))
        row = cur.fetchone()
    assert row is not None
    return int(row[0])


def _by_message(hits) -> dict[int, object]:
    assert len({h.message_id for h in hits}) == len(hits), "one hit per message"
    return {h.message_id: h for h in hits}


# --- two votes -----------------------------------------------------------

def test_a_code_only_in_an_attachment_gets_both_lexical_votes(db_conn) -> None:
    ids = seed_issue_archive(db_conn)
    parsed = parse_query(ISSUE_CODE)
    first = _by_message(arm_bm25_messages(db_conn, parsed, _CFG, limit=50))
    second = _by_message(
        arm_bm25_attachment_chunks(db_conn, parsed, _CFG, limit=50))
    assert set(first) == set(second) == {ids["code"]}
    for hit in (first[ids["code"]], second[ids["code"]]):
        assert hit.chunk_table == "attachment_chunks"
        assert hit.chunk_id is not None
        assert hit.arm_score > 0
        assert hit.rank == 1


def test_words_in_different_chunks_get_arm_1_only(db_conn) -> None:
    # What "the same as a body match" gives: arm 1 finds the document, arm
    # 5 finds no single chunk holding the whole query (as arm 2 for bodies).
    ids = seed_issue_archive(db_conn)
    parsed = parse_query("alpha omega")
    assert set(_by_message(arm_bm25_messages(db_conn, parsed, _CFG, limit=50))) \
        == {ids["far"]}
    assert arm_bm25_attachment_chunks(db_conn, parsed, _CFG, limit=50) == []


# --- arm 1 ---------------------------------------------------------------

def test_arm_1_adds_an_attachment_match_to_a_body_match(db_conn) -> None:
    acct = seed_account(db_conn)
    doc = seed_document(db_conn, "zebra", ["the zebra appendix"])
    body_only = seed_message(db_conn, acct, "body_only", body="a zebra report")
    both = seed_message(db_conn, acct, "both", body="a zebra report",
                        attachments=[("appendix.pdf", doc)])
    attachment_only = seed_message(db_conn, acct, "attachment_only",
                                   attachments=[("appendix.pdf", doc)])
    db_conn.commit()
    hits = _by_message(arm_bm25_messages(
        db_conn, parse_query("zebra"), _CFG, limit=50))
    assert set(hits) == {body_only, both, attachment_only}
    assert hits[both].arm_score > hits[body_only].arm_score
    assert hits[both].arm_score == pytest.approx(
        hits[body_only].arm_score + hits[attachment_only].arm_score)
    # A message that matches in itself is a message hit; only an
    # attachment-only one reports its chunk.
    assert (hits[both].chunk_table, hits[both].chunk_id) == ("message", None)
    assert hits[attachment_only].chunk_table == "attachment_chunks"
    assert hits[attachment_only].chunk_id == _chunk_id(db_conn, doc)
    assert [h.rank for h in sorted(hits.values(), key=lambda h: h.rank)] \
        == [1, 2, 3]


def test_arm_1_scores_the_best_document_a_message_carries(db_conn) -> None:
    acct = seed_account(db_conn)
    thin = seed_document(db_conn, "thin", ["zebra"])
    dense = seed_document(db_conn, "dense", ["zebra zebra zebra zebra"])
    one = seed_message(db_conn, acct, "one", attachments=[("t.pdf", thin)])
    two = seed_message(db_conn, acct, "two",
                       attachments=[("t.pdf", thin), ("d.pdf", dense)])
    db_conn.commit()
    hits = _by_message(arm_bm25_messages(
        db_conn, parse_query("zebra"), _CFG, limit=50))
    assert hits[two].arm_score > hits[one].arm_score
    assert hits[two].chunk_id == _chunk_id(db_conn, dense)


def test_arm_1_respects_its_limit_across_both_halves(db_conn) -> None:
    acct = seed_account(db_conn)
    doc = seed_document(db_conn, "zebra", ["zebra"])
    for i in range(3):
        seed_message(db_conn, acct, f"b{i}", body="zebra")
        seed_message(db_conn, acct, f"a{i}", attachments=[("z.pdf", doc)])
    db_conn.commit()
    hits = arm_bm25_messages(db_conn, parse_query("zebra"), _CFG, limit=4)
    assert len(hits) == 4
    assert [h.rank for h in hits] == [1, 2, 3, 4]


# --- arm 5 ---------------------------------------------------------------

def test_arm_5_casts_one_vote_per_message(db_conn) -> None:
    # `rrf_fuse` adds every hit, so a long document with many matching
    # chunks would otherwise outvote everything by itself.
    acct = seed_account(db_conn)
    doc = seed_document(db_conn, "long", [
        "zebra", "zebra zebra zebra", "zebra zebra", "zebra", "zebra"])
    mid = seed_message(db_conn, acct, "m", attachments=[("long.pdf", doc)])
    db_conn.commit()
    hits = arm_bm25_attachment_chunks(
        db_conn, parse_query("zebra"), _CFG, limit=50)
    assert [h.message_id for h in hits] == [mid]
    # Its best chunk.
    assert hits[0].chunk_id == _chunk_id(db_conn, doc, 1)


def test_arm_5_caps_the_carriers_of_one_document_newest_first(db_conn) -> None:
    acct = seed_account(db_conn)
    doc = seed_document(db_conn, "newsletter", ["zebra"])
    cfg = SearchConfig(arm4_fanout_cap=3)
    carriers = [seed_message(db_conn, acct, f"m{i}", day=i,
                             attachments=[("n.pdf", doc)])
                for i in range(cfg.arm4_fanout_cap + 2)]
    db_conn.commit()
    hits = arm_bm25_attachment_chunks(
        db_conn, parse_query("zebra"), cfg, limit=50)
    assert {h.message_id for h in hits} == set(carriers[-cfg.arm4_fanout_cap:])


def test_arm_5_applies_the_filters_before_its_limit(db_conn) -> None:
    # Arm 4 takes its top chunks archive-wide and filters afterwards, so a
    # narrow ACL can leave it nothing. A lexical arm has a cheaper order.
    mine, theirs = seed_account(db_conn, "mine"), seed_account(db_conn, "theirs")
    weak = seed_document(db_conn, "weak", ["one zebra among many other words"])
    strong = seed_document(db_conn, "strong", ["zebra zebra zebra zebra"])
    wanted = seed_message(db_conn, mine, "w", attachments=[("w.pdf", weak)])
    seed_message(db_conn, theirs, "s", attachments=[("s.pdf", strong)])
    db_conn.commit()
    hits = arm_bm25_attachment_chunks(
        db_conn, parse_query(f"zebra account_id:{mine}"), _CFG, limit=1)
    assert [h.message_id for h in hits] == [wanted]


def test_arm_5_matches_the_whole_query_in_one_chunk(db_conn) -> None:
    acct = seed_account(db_conn)
    doc = seed_document(db_conn, "d", ["alpha omega together"])
    mid = seed_message(db_conn, acct, "m", attachments=[("d.pdf", doc)])
    db_conn.commit()
    hits = arm_bm25_attachment_chunks(
        db_conn, parse_query("alpha omega"), _CFG, limit=50)
    assert [h.message_id for h in hits] == [mid]


@pytest.mark.parametrize("query", ["", "from:bob"])
def test_arm_5_has_nothing_to_rank_without_free_text(db_conn, query) -> None:
    seed_issue_archive(db_conn)
    assert arm_bm25_attachment_chunks(
        db_conn, parse_query(query), _CFG, limit=50) == []


def test_arm_5_can_use_the_fts_index(db_conn) -> None:
    seed_issue_archive(db_conn)
    sql, params = attachment_chunks_arm_sql(
        parse_query("zanzibar"), _CFG, limit=50)
    with db_conn.cursor() as cur:
        cur.execute("SET LOCAL enable_seqscan = off")
        cur.execute("EXPLAIN (FORMAT TEXT) " + sql, params)
        plan = "\n".join(r[0] for r in cur.fetchall())
    assert "attachment_chunks_fts_idx" in plan


# --- every arm -----------------------------------------------------------

def _all_arms(conn, parsed):
    return [
        arm_bm25_messages(conn, parsed, _CFG, limit=50),
        arm_bm25_chunks(conn, parsed, _CFG, limit=50),
        arm_vector_chunks(conn, parsed, _CFG, _QVEC, limit=50),
        arm_vector_attachment_chunks(conn, parsed, _CFG, _QVEC, limit=50),
        arm_bm25_attachment_chunks(conn, parsed, _CFG, limit=50),
    ]


def test_an_excluded_word_in_an_attachment_excludes_from_every_arm(
    db_conn,
) -> None:
    ids = seed_issue_archive(db_conn)
    run_embed_worker_once(db_conn, _CFG, FakeEmbeddings())
    secret = ids["invoice_secret"]
    # The control: without the exclusion the arms that can see it, do.
    seen_by = [any(h.message_id == secret for h in arm)
               for arm in _all_arms(db_conn, parse_query("invoice"))]
    assert seen_by == [True, True, True, True, False]
    kryptonite = [any(h.message_id == secret for h in arm)
                  for arm in _all_arms(db_conn, parse_query("kryptonite"))]
    assert kryptonite[0] and kryptonite[4]

    for arm in _all_arms(db_conn, parse_query("invoice -kryptonite")):
        assert all(h.message_id != secret for h in arm)


def test_the_pool_fuses_five_arms(db_conn, db_dsn, monkeypatch) -> None:
    from localmail.db import open_pool
    seed_issue_archive(db_conn)
    run_embed_worker_once(db_conn, _CFG, FakeEmbeddings())
    seen: list[int] = []
    real = searcher_module.rrf_fuse

    def spy(arms, k):
        seen.append(len(arms))
        return real(arms, k)

    monkeypatch.setattr(searcher_module, "rrf_fuse", spy)
    pool = open_pool(db_dsn)
    try:
        searcher_module.Searcher(
            pool=pool, cfg=_CFG, embeddings=FakeEmbeddings(), reranker=None,
            rewriter=None,
        ).search(ISSUE_CODE, allowed_account_ids=None)
    finally:
        pool.close()
    assert seen == [5]
