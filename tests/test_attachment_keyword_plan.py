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

from localmail.search.arms import _message_where, message_text_match_sql
from localmail.search.attachment_text_match import (
    carries_document_sql, matching_documents_sql,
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


def test_the_chunk_match_can_use_the_fts_index(db_conn) -> None:
    seed_issue_archive(db_conn)
    documents = matching_documents_sql(parse_query("zanzibar"))
    assert documents is not None
    with db_conn.cursor() as cur:
        # Eligibility at fixture scale: a dozen chunks are cheaper to scan.
        cur.execute("SET LOCAL enable_seqscan = off")
        cur.execute("EXPLAIN (FORMAT TEXT) " + documents[0], documents[1])
        text = "\n".join(r[0] for r in cur.fetchall())
    assert "attachment_chunks_fts_idx" in text
