# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The lexical arm over attachment text (#475): arm 5.

A match that exists only in an attachment's text gets two lexical votes in
the fusion, as a body match does: arm 1 (``arm_bm25_messages``) finds the
*document* that matches, and this arm finds a single *chunk* holding the
whole query. That mirrors arms 1 and 2 for bodies, with the same
consequence: words spread over different chunks of one document get arm
1's vote and not this one.

Three ways it differs from arm 4, its vector sibling:

- **One hit per message**, its best chunk. ``rrf_fuse`` adds every hit's
  contribution, so a long document with fifty matching chunks would cast
  fifty votes and fill the arm's budget by itself.
- **The message filters apply before the limit.** Arm 4 takes its top
  chunks archive-wide and filters afterwards, so under a narrow ACL, a date
  range or ``from:`` the top chunks can all belong to messages the caller
  may not see, and the arm returns nothing. A vector arm has no cheaper
  order; a lexical one does.
- **The carriers are resolved per document, not per chunk**: every chunk
  of a document has the same carriers, and a common word matches thousands
  of chunks.

The per-document cap on carriers is ``arm4_fanout_cap``, shared with arm 4
because it bounds the same thing: how many copies of one popular document
(a newsletter PDF) may take the arm's budget.
"""
from __future__ import annotations

from typing import Any

import psycopg

from localmail.config import SearchConfig
from localmail.search.arms import _message_where, build_lexical_tsquery
from localmail.search.attachment_text_match import carrying_messages_sql
from localmail.search.query import ParsedQuery
from localmail.search.retrieval_plan import PREPARE_RETRIEVAL
from localmail.search.searcher import ArmHit


def attachment_chunks_arm_sql(
    parsed: ParsedQuery, cfg: SearchConfig, limit: int,
) -> tuple[str, list[Any]]:
    """The arm's statement: ``(message_id, chunk_id, score)`` rows, best
    first. Pure, so the plan test explains exactly what the arm runs.

    ``matched`` is read twice, so Postgres materialises it: the chunks are
    found and ranked once.
    """
    where_extra, where_params = _message_where(parsed)
    tsq_sql, tsq_params = build_lexical_tsquery(
        parsed.free_text, parsed.expansion_terms
    )
    sql = f"""
        WITH matched AS (
            SELECT c.id AS chunk_id, c.sha256,
                   ts_rank_cd(c.fts, {tsq_sql}) AS score
            FROM attachment_chunks c
            WHERE c.fts @@ {tsq_sql}
        ),
        carriers AS (
            SELECT d.sha256, m.id AS message_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY d.sha256
                       ORDER BY m.date_sent DESC NULLS LAST, m.id DESC
                   ) AS rn
            FROM (SELECT DISTINCT sha256 FROM matched) d
            {carrying_messages_sql("d.sha256", alias="m",
                                   columns="m.id, m.date_sent",
                                   where_extra=where_extra)}
        ),
        best AS (
            SELECT DISTINCT ON (ca.message_id)
                   ca.message_id, mt.chunk_id, mt.score
            FROM matched mt JOIN carriers ca USING (sha256)
            WHERE ca.rn <= %s
            ORDER BY ca.message_id, mt.score DESC, mt.chunk_id
        )
        SELECT message_id, chunk_id, score
        FROM best
        ORDER BY score DESC, message_id
        LIMIT %s
    """
    params: list[Any] = [*tsq_params, *tsq_params, *where_params,
                         cfg.arm4_fanout_cap, limit]
    return sql, params


def arm_bm25_attachment_chunks(
    conn: psycopg.Connection,
    parsed: ParsedQuery,
    cfg: SearchConfig,
    limit: int,
) -> list[ArmHit]:
    """Arm 5: tsvector FTS over ``attachment_chunks.fts``, one hit per
    message carrying a chunk that matches the whole query.

    Reads no embedding, so a chunk is found from the moment it is inserted.
    ``[]`` without free text, like the other lexical arms.
    """
    if not parsed.free_text.strip():
        return []
    sql, params = attachment_chunks_arm_sql(parsed, cfg, limit)
    with conn.cursor() as cur:
        cur.execute(sql, params, prepare=PREPARE_RETRIEVAL)
        rows = cur.fetchall()
    return [
        ArmHit(message_id=mid, chunk_id=cid, chunk_table="attachment_chunks",
               arm_score=float(score), rank=rank)
        for rank, (mid, cid, score) in enumerate(rows, start=1)
    ]
