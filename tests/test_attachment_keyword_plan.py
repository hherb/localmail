# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""#475: the plans the attachment keyword search depends on.

The attachment predicate must be computed once, ahead of the outer scan
(an ``InitPlan``). Written as ``EXISTS`` it is a per-row ``SubPlan``, which
walks the whole archive for a rare or absent word: correct rows, about a
thousand times slower. Nothing about the answers changes, so the plan is
what is pinned, with the ``EXISTS`` form as the negative control.
"""

from __future__ import annotations

import json
from typing import Any

import psycopg
import pytest

from localmail.config import SearchConfig
from localmail.search.arm_attachment_text import attachment_chunks_arm_sql
from localmail.search.arms import (
    _message_where, arm_bm25_messages, message_text_match_sql,
)
from localmail.search.attachment_text_match import (
    carries_document_sql, matching_documents_sql, message_exclusion_sql,
)
from localmail.search.date_keyset import compose_date_keyset_sql
from localmail.search.query import parse_query
from tests._attachment_text_corpus import seed_issue_archive


def _plan(conn: psycopg.Connection, sql: str, params: list[Any]) -> dict:
    with conn.cursor() as cur:
        cur.execute("EXPLAIN (FORMAT JSON) " + sql, params)
        row = cur.fetchone()
    assert row is not None
    plan = row[0] if not isinstance(row[0], str) else json.loads(row[0])
    return plan[0]["Plan"]


def _chunk_scan_parents(node: dict, inherited: str | None = None) -> set[str]:
    """For every scan of ``attachment_chunks``: whether it runs inside an
    ``InitPlan`` (once), a ``SubPlan`` (per outer row), or neither."""
    relationship = node.get("Parent Relationship")
    if relationship in ("InitPlan", "SubPlan"):
        inherited = relationship
    found: set[str] = set()
    if node.get("Relation Name") == "attachment_chunks":
        found.add(inherited or "main")
    for child in node.get("Plans", []):
        found |= _chunk_scan_parents(child, inherited)
    return found


def _walk(match_sql: str, match_params: list[Any], where_extra: str,
          where_params: list[Any]) -> tuple[str, list[Any]]:
    sql = compose_date_keyset_sql(where=f"{match_sql} {where_extra}",
                                  order="desc")
    return sql, [*match_params, *where_params, 51]


def test_the_walk_computes_the_attachment_match_once(db_conn) -> None:
    seed_issue_archive(db_conn)
    parsed = parse_query("zanzibar")
    where_extra, where_params = _message_where(parsed)
    plan = _plan(db_conn, *_walk(*message_text_match_sql(parsed),
                                 where_extra, where_params))
    assert _chunk_scan_parents(plan) == {"InitPlan"}


def test_the_exists_spelling_is_a_per_row_subplan(db_conn) -> None:
    # The negative control: same rows, the plan the walk must not have.
    seed_issue_archive(db_conn)
    parsed = parse_query("zanzibar")
    documents = matching_documents_sql(parsed)
    assert documents is not None
    exists = (
        "(m.fts_v2 @@ websearch_to_tsquery('simple', %s) OR EXISTS ("
        f"SELECT 1 FROM ({documents[0]}) d"
        f" WHERE {carries_document_sql('m', 'd.sha256')}))"
    )
    plan = _plan(db_conn, *_walk(exists, ["zanzibar", *documents[1]], "", []))
    assert "SubPlan" in _chunk_scan_parents(plan)


def test_the_exclusion_computes_its_attachment_match_once(db_conn) -> None:
    seed_issue_archive(db_conn)
    parsed = parse_query("invoice -kryptonite")
    where_extra, where_params = _message_where(parsed)
    plan = _plan(db_conn, *_walk(*message_text_match_sql(parsed),
                                 where_extra, where_params))
    # Two arrays: the match and the exclusion. Neither is per row.
    assert _chunk_scan_parents(plan) == {"InitPlan"}


def _only_bitmap_scans(cur: psycopg.Cursor) -> None:
    """Leave the planner the GIN index or nothing. With sequential scans
    off alone, it may still walk ``attachment_chunks_blob_idx`` in order for
    the ``DISTINCT`` and test ``fts`` as a filter, and whether it does
    depends on the table's statistics: these tests failed on a database
    that autoanalyze had just visited."""
    cur.execute("SET LOCAL enable_seqscan = off")
    cur.execute("SET LOCAL enable_indexscan = off")
    cur.execute("SET LOCAL enable_indexonlyscan = off")


def test_the_chunk_match_can_use_the_fts_index(db_conn) -> None:
    seed_issue_archive(db_conn)
    documents = matching_documents_sql(parse_query("zanzibar"))
    assert documents is not None
    with db_conn.cursor() as cur:
        # Eligibility at fixture scale: a dozen chunks are cheaper to scan.
        _only_bitmap_scans(cur)
        cur.execute("EXPLAIN (FORMAT TEXT) " + documents[0], documents[1])
        text = "\n".join(r[0] for r in cur.fetchall())
    assert "attachment_chunks_fts_idx" in text


def test_the_exclusion_asks_the_index_a_positive_question(db_conn) -> None:
    """``-qantas`` excludes the documents holding ``qantas``. Asked as
    ``fts @@ !!(!qantas)`` the index cannot help and every chunk is read:
    105 ms on the DGX archive against 5 ms for ``fts @@ qantas``."""
    seed_issue_archive(db_conn)
    exclusion = message_exclusion_sql(parse_query("invoice -zanzibar -\"a b\""))
    assert exclusion is not None
    with db_conn.cursor() as cur:
        _only_bitmap_scans(cur)
        cur.execute("EXPLAIN (FORMAT TEXT) SELECT m.id FROM messages m WHERE "
                    + exclusion[0], exclusion[1])
        lines = [r[0] for r in cur.fetchall()]
    conditions = [line for line in lines
                  if "Index Cond" in line and "fts @@" in line]
    assert conditions and all("!" not in c for c in conditions), lines


# --- the documents drive the join to their messages ----------------------

def _join_filters(node: dict) -> list[str]:
    found = [node["Join Filter"]] if "Join Filter" in node else []
    for child in node.get("Plans", []):
        found += _join_filters(child)
    return found


def _recorded_arm1_sql(conn, monkeypatch, query: str) -> tuple[str, list[Any]]:
    seen: list[tuple[str, list[Any]]] = []
    original = psycopg.Cursor.execute

    def recording(self, sql, params=None, **kwargs):
        seen.append((sql, params))
        return original(self, sql, params, **kwargs)

    monkeypatch.setattr(psycopg.Cursor, "execute", recording)
    arm_bm25_messages(conn, parse_query(query), SearchConfig(), 50)
    monkeypatch.undo()
    return seen[-1]


def _statements(conn, monkeypatch) -> dict[str, tuple[str, list[Any]]]:
    parsed = parse_query("blackbutt -zzz")
    match = message_text_match_sql(parsed)
    where_extra, where_params = _message_where(parsed)
    return {
        "walk": _walk(match[0], match[1], where_extra, where_params),
        "arm 1": _recorded_arm1_sql(conn, monkeypatch, "blackbutt -zzz"),
        "arm 5": attachment_chunks_arm_sql(parsed, SearchConfig(), 50),
    }


@pytest.mark.parametrize("name", ["walk", "arm 1", "arm 5"])
def test_a_document_is_never_matched_to_messages_by_a_join_filter(
    db_conn, monkeypatch, name: str,
) -> None:
    """Which message carries a document is a containment test on
    ``messages.attachments``. As a join condition the planner may put
    ``messages`` on the outside and test every message against every
    document: measured on the DGX archive, arm 1 for ``qantas`` (538
    documents, estimated at 13) took 3.1 s that way and 35 ms with the
    documents driving. So each consumer asks per document, in a ``LATERAL``
    subquery the planner cannot reorder.

    Bitmap scans are switched off to take away the only index path: a join
    written as ``JOIN … ON`` then has to show its join filter, at any
    scale, where the lateral form still tests inside its own scan.
    """
    seed_issue_archive(db_conn)
    sql, params = _statements(db_conn, monkeypatch)[name]
    with db_conn.cursor() as cur:
        cur.execute("SET LOCAL enable_bitmapscan = off")
    filters = _join_filters(_plan(db_conn, sql, params))
    assert [f for f in filters if "@>" in f] == []


# --- a later word reads only the documents still in the running ----------

def _chunk_scans(node: dict) -> list[dict]:
    found = [node] if node.get("Relation Name") == "attachment_chunks" else []
    for child in node.get("Plans", []):
        found += _chunk_scans(child)
    return found


def _conditions(node: dict) -> str:
    """Every condition on a scan, its bitmap index children included."""
    text = " ".join(str(node.get(key, "")) for key in
                    ("Index Cond", "Recheck Cond", "Filter"))
    for child in node.get("Plans", []):
        text += " " + _conditions(child)
    return text


def test_only_the_first_word_is_looked_up_archive_wide(db_conn) -> None:
    """Each required word used to be its own archive-wide scan, intersected
    afterwards, so a query cost the sum of its words' posting lists even
    when nothing matched: measured on the DGX archive, 411 ms for a
    ten-word question and 2.9 s for a pasted paragraph (review of #477).
    Now every word after the first reads only the documents that still
    hold all the words before it."""
    seed_issue_archive(db_conn)
    documents = matching_documents_sql(parse_query("alpha beta gamma delta"))
    assert documents is not None
    scans = _chunk_scans(_plan(db_conn, documents[0], documents[1]))
    unrestricted = [s for s in scans if "sha256" not in _conditions(s)]
    assert len(scans) == 4 and len(unrestricted) == 1


def test_the_longest_word_is_the_one_looked_up_archive_wide(db_conn) -> None:
    """Which word goes first decides the cost: after a rare word few
    documents are left for the others to read. Nothing here knows how rare
    a word is, but short words are the common ones (`the`, `of`, `in`), so
    the longest goes first. Measured on the DGX archive, a ten-word
    question took 133 ms in typed order (it opens with `what was the`)."""
    seed_issue_archive(db_conn)
    documents = matching_documents_sql(parse_query("of the zanzibar in"))
    assert documents is not None
    scans = _chunk_scans(_plan(db_conn, documents[0], documents[1]))
    unrestricted = [s for s in scans if "sha256" not in _conditions(s)]
    assert len(unrestricted) == 1
    assert "zanzibar" in _conditions(unrestricted[0])
