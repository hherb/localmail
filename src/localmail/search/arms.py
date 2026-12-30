# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""SQL retrieval arms for hybrid search: BM25 (messages, chunks) + vector (chunks, attachment_chunks).

Each arm is a pure function `(conn, parsed_query, cfg, ...) -> list[ArmHit]`.

Arms 1 and 2 use PostgreSQL tsvector FTS with ts_rank_cd for scoring.
Arm 3 uses pgvector cosine distance over halfvec embeddings on message_chunks.
Arm 4 uses pgvector cosine distance over halfvec embeddings on attachment_chunks,
    joined to messages via JSONB containment on messages.attachments.
"""

from __future__ import annotations

from typing import Any

import psycopg

from localmail.config import SearchConfig
from localmail.search.attachment_names import (
    NAME_CONTAINS_SQL, NAMES_TSV_SQL, names_match_sql,
)
from localmail.search.attachment_presence import HAS_ATTACHMENT_SQL
from localmail.search.attachment_text_match import (
    carries_document_sql, carrying_messages_sql, message_exclusion_sql,
    message_match_sql,
    ranked_documents_sql,
)
from localmail.search.query import ParsedQuery, SearchFilters
from localmail.search.retrieval_plan import PREPARE_RETRIEVAL
from localmail.search.searcher import ArmHit
from localmail.search.sender_identity import FROM_ME_SQL

#: pgvector's own ceiling on ``hnsw.ef_search``; a larger ``SET`` raises.
#: Deep paging doubles the arms' limit up to ``candidates_per_arm_max``, and
#: arm 4 multiplies it again, so the wish can pass this (#426 review).
HNSW_EF_SEARCH_MAX = 1000


def _ef_search(cfg: SearchConfig, wanted: int) -> int:
    # shortcut: past the ceiling HNSW may return fewer than `wanted`
    # candidates; the arm then fills less of its budget, which beats a 500.
    return min(max(int(cfg.hnsw_ef_search), int(wanted)), HNSW_EF_SEARCH_MAX)


def _filter_sql(filters: SearchFilters) -> tuple[str, list[Any]]:
    """Build a WHERE clause fragment + parameter list from SearchFilters.

    Returns (" AND ...sql...", [params]) or ("", []) if no filters.
    Callers splice the result directly after their existing WHERE clause.
    """
    parts: list[str] = []
    params: list[Any] = []
    if filters.accounts:
        parts.append("m.account_id = ANY(%s)")
        params.append(filters.accounts)
    if filters.account_ids:
        parts.append("m.account_id = ANY(%s)")
        params.append(filters.account_ids)
    # The date inclusivity (after >=, before <) and the substring ILIKE
    # operators below are an agent-facing contract documented in the MCP
    # `search` tool's Field descriptions (mcp/server.py). Changing an operator
    # here means updating that prose — the coupling is pinned by
    # tests/test_mcp_filter_semantics.py.
    if filters.from_substr:
        parts.append("(m.from_addr ILIKE %s OR m.from_name ILIKE %s)")
        like = f"%{filters.from_substr}%"
        params.extend([like, like])
    if filters.to_substr:
        parts.append("EXISTS (SELECT 1 FROM unnest(m.to_addrs) t WHERE t ILIKE %s)")
        params.append(f"%{filters.to_substr}%")
    if filters.subject_substr:
        parts.append("m.subject ILIKE %s")
        params.append(f"%{filters.subject_substr}%")
    if filters.attachment_name_substr:
        parts.append(NAME_CONTAINS_SQL)
        params.append(filters.attachment_name_substr)
    if filters.after:
        parts.append("m.date_sent >= %s")
        params.append(filters.after)
    if filters.before:
        parts.append("m.date_sent < %s")
        params.append(filters.before)
    if filters.has_attachment is True:
        parts.append(HAS_ATTACHMENT_SQL)
    if filters.has_attachment is False:
        parts.append(f"NOT {HAS_ATTACHMENT_SQL}")
    if filters.from_me is not None:
        # Raised, not skipped: a skipped filter is an unfiltered answer (#364).
        if filters.my_addresses is None:
            raise RuntimeError(
                "from_me filter: my_addresses is unresolved; Searcher.search"
                " resolves it from the caller's access list"
            )
        parts.append(FROM_ME_SQL if filters.from_me else f"NOT {FROM_ME_SQL}")
        params.append(list(filters.my_addresses))
    if filters.folders:
        parts.append(
            "EXISTS (SELECT 1 FROM message_labels ml JOIN mailboxes mb ON mb.id = ml.mailbox_id"
            " WHERE ml.message_id = m.id AND mb.name = ANY(%s))"
        )
        params.append(filters.folders)
    if filters.folder_ids:
        # No join to mailboxes needed — we have the PKs directly.
        parts.append(
            "EXISTS (SELECT 1 FROM message_labels ml"
            " WHERE ml.message_id = m.id AND ml.mailbox_id = ANY(%s))"
        )
        params.append(filters.folder_ids)
    if filters.label:
        parts.append(
            "EXISTS (SELECT 1 FROM message_labels ml JOIN mailboxes mb ON mb.id = ml.mailbox_id"
            " WHERE ml.message_id = m.id AND mb.name ILIKE %s)"
        )
        params.append(filters.label)
    if filters.languages:
        # `messages.body_lang` is populated per-message by language detection
        # (migration 0015). NULL rows are excluded — lang filtering is opt-in.
        # The leading `IS NOT NULL` matches the partial index predicate so
        # the planner uses `messages_body_lang_idx` even on tables where the
        # column is sparsely populated.
        parts.append("m.body_lang IS NOT NULL AND m.body_lang = ANY(%s)")
        params.append(list(filters.languages))
    if not parts:
        return "", []
    return " AND " + " AND ".join(parts), params


def _message_where(parsed: ParsedQuery) -> tuple[str, list[Any]]:
    """``_filter_sql`` plus the query's ``-word`` exclusions on the message.

    Applied by every retrieval path, not left to the lexical tsquery: the
    vector arms match no words, ``arm_bm25_chunks`` negates per chunk, and an
    OR-ed ``--smart`` synonym bypasses the free text's ``!word`` (#419). The
    exclusion reads everything a positive word can match: ``fts_v2``
    (subject, body, addresses), the file names (#426), and the extracted
    text of the message's attachments (#475, any chunk of any of them).
    """
    sql, params = _filter_sql(parsed.filters)
    if parsed.excluded_text:
        sql += (" AND m.fts_v2 @@ websearch_to_tsquery('simple', %s)"
                f" AND {NAMES_TSV_SQL} @@ websearch_to_tsquery('simple', %s)")
        params = [*params, parsed.excluded_text, parsed.excluded_text]
    attachment_exclusion = message_exclusion_sql(parsed)
    if attachment_exclusion is not None:
        sql += f" AND {attachment_exclusion[0]}"
        params = [*params, *attachment_exclusion[1]]
    return sql, params


def build_lexical_tsquery(
    free_text: str, expansion_terms: list[str]
) -> tuple[str, list[str]]:
    """Build an OR-combined tsquery fragment + its params.

    The free text goes through ``websearch_to_tsquery``, so ``OR``,
    ``"quoted phrase"`` and ``-excluded`` work, and malformed syntax never
    raises (#419). With no expansion terms that call is the whole fragment.
    Each expansion term adds one OR-ed ``plainto_tsquery``: the rewriter's
    synonyms are plain words, so a message matching only a synonym is still
    retrieved.

    An OR-ed synonym is not subject to the free text's ``!word`` here; the
    callers re-apply the exclusions to the message via ``_message_where``.

    When expansion terms are present the fragment is wrapped in parentheses
    so the ``@@`` operator in callers binds to the full OR-chain rather than
    only the first alternative (operator precedence: ``@@`` > ``||``).
    """
    free_sql = "websearch_to_tsquery('simple', %s)"
    if not expansion_terms:
        return free_sql, [free_text]
    inner = " || ".join(
        [free_sql, *["plainto_tsquery('simple', %s)"] * len(expansion_terms)]
    )
    return f"({inner})", [free_text, *expansion_terms]


def message_text_match_sql(parsed: ParsedQuery) -> tuple[str, list[Any]]:
    """The date walk's text match, a predicate on ``m``: the query matches
    the message (``fts_v2``), its attachments' file names (#426), or the
    extracted text of a document it carries (#475).

    Three halves OR-ed, never one match over a concatenation, so each keeps
    its own index. The price is the one ``attachment_names`` states: the
    required words must all sit in one half (and, for attachment text, in
    one document). The attachment half is absent for a query with no
    positive term; see ``attachment_text_match``.
    """
    tsq_sql, tsq_params = build_lexical_tsquery(
        parsed.free_text, parsed.expansion_terms
    )
    parts = [f"m.fts_v2 @@ {tsq_sql}", names_match_sql(tsq_sql)]
    params: list[Any] = [*tsq_params, *tsq_params, *tsq_params]
    attachment_match = message_match_sql(parsed)
    if attachment_match is not None:
        parts.append(attachment_match[0])
        params.extend(attachment_match[1])
    return "(" + " OR ".join(parts) + ")", params


def arm_bm25_messages(
    conn: psycopg.Connection,
    parsed: ParsedQuery,
    cfg: SearchConfig,
    limit: int,
) -> list[ArmHit]:
    """tsvector FTS over messages.fts_v2 with per-field boosts via ts_rank_cd.

    Field weight order for ts_rank_cd float4[] is [D, C, B, A]:
      D = to_addrs, C = body, B = from, A = subject

    Attachment file names match too, ranked at the subject's weight; see
    ``attachment_names`` for why they are a separate tsvector (#426). The
    two are ranked apart and summed, never concatenated: ``||`` re-checks
    the 1 MiB tsvector cap, so two halves that each fit could raise on
    every search matching that message.

    And so does attachment *text* (#475), per document: a message carrying
    a document that matches (``attachment_text_match``) is returned, and
    the best such document's best chunk adds its ``ts_rank_cd`` at the
    body's weight. This is the first of the two lexical votes an
    attachment-only match gets; ``arm_bm25_attachment_chunks`` is the
    second. The two halves are scored apart and summed per message, so
    each keeps its index, and neither is cut before the sum: a per-half
    limit would drop a message whose two halves together belong in the
    top.
    """
    if not parsed.free_text.strip():
        return []
    boosts = cfg.bm25_field_boosts
    raw = [
        boosts.get("to", 0.5),
        boosts.get("body", 1.0),
        boosts.get("from", 2.0),
        boosts.get("subject", 3.0),
    ]
    # ts_rank_cd requires all weights in [0, 1]; normalize by the max value.
    # If all boosts are <= 0 (degenerate config), fall back to all-ones so
    # the arm still ranks by match strength rather than returning 0 for
    # every row.
    max_w = max(raw)
    weights = [1.0] * len(raw) if max_w <= 0 else [w / max_w for w in raw]
    body_weight = weights[_BODY_WEIGHT_INDEX]
    where_extra, where_params = _message_where(parsed)
    tsq_sql, tsq_params = build_lexical_tsquery(
        parsed.free_text, parsed.expansion_terms
    )
    # The message's own half: its text and its file names.
    halves = [f"""
            SELECT m.id,
                   ts_rank_cd(%s::float4[], m.fts_v2, {tsq_sql})
                   + ts_rank_cd(%s::float4[], {NAMES_TSV_SQL}, {tsq_sql})
                       AS score,
                   NULL::bigint AS chunk_id, TRUE AS in_message
            FROM messages m
            WHERE (m.fts_v2 @@ {tsq_sql} OR {names_match_sql(tsq_sql)})
            {where_extra}"""]
    params: list[Any] = [weights, *tsq_params, weights, *tsq_params,
                         *tsq_params, *tsq_params, *tsq_params,
                         *where_params]
    # The attachment half (#475): the best matching document each message
    # carries, scored by its best chunk.
    documents = ranked_documents_sql(parsed, weight=body_weight, among=None)
    if documents is not None:
        halves.append(f"""
            SELECT id, score, chunk_id, FALSE AS in_message FROM (
                SELECT DISTINCT ON (m.id) m.id, d.score, d.chunk_id
                FROM ({documents[0]}) d
                {carrying_messages_sql("d.sha256", alias="m", columns="m.id",
                                       where_extra=where_extra)}
                ORDER BY m.id, d.score DESC, d.chunk_id
            ) best_document""")
        params.extend([*documents[1], *where_params])
    sql = f"""
        WITH hits AS ({" UNION ALL ".join(halves)}
        ),
        ranked AS (
            SELECT id, sum(score) AS score,
                   bool_or(in_message) AS in_message,
                   max(chunk_id) AS chunk_id
            FROM hits
            GROUP BY id
            ORDER BY score DESC
            LIMIT %s
        )
        SELECT id, score, in_message, chunk_id,
               ROW_NUMBER() OVER (ORDER BY score DESC) FROM ranked
    """
    params.append(limit)
    with conn.cursor() as cur:
        cur.execute(sql, params, prepare=PREPARE_RETRIEVAL)
        rows = cur.fetchall()
    hits: list[ArmHit] = []
    for mid, score, in_message, chunk_id, rank in rows:
        # A message that matches in itself is a message hit, whatever its
        # attachments add to the score. Only an attachment-only match
        # reports its chunk, so its snippet shows why it is there.
        attachment_only = not in_message and chunk_id is not None
        hits.append(ArmHit(
            message_id=mid,
            chunk_id=chunk_id if attachment_only else None,
            chunk_table="attachment_chunks" if attachment_only else "message",
            arm_score=float(score), rank=int(rank),
        ))
    return hits


#: Where the body's weight sits in arm 1's ``ts_rank_cd`` array, whose
#: order is [D, C, B, A] = [to, body, from, subject].
_BODY_WEIGHT_INDEX = 1


def arm_bm25_chunks(
    conn: psycopg.Connection,
    parsed: ParsedQuery,
    cfg: SearchConfig,
    limit: int,
) -> list[ArmHit]:
    """tsvector FTS over message_chunks.fts with default ts_rank_cd weights."""
    if not parsed.free_text.strip():
        return []
    where_extra, where_params = _message_where(parsed)
    tsq_sql, tsq_params = build_lexical_tsquery(
        parsed.free_text, parsed.expansion_terms
    )
    sql = f"""
        WITH ranked AS (
            SELECT mc.message_id, mc.id AS chunk_id,
                   ts_rank_cd(mc.fts, {tsq_sql}) AS score
            FROM message_chunks mc JOIN messages m ON m.id = mc.message_id
            WHERE mc.fts @@ {tsq_sql}
            {where_extra}
            ORDER BY score DESC
            LIMIT %s
        )
        SELECT message_id, chunk_id, score,
               ROW_NUMBER() OVER (ORDER BY score DESC) FROM ranked
    """
    params: list[Any] = [*tsq_params, *tsq_params, *where_params, limit]
    with conn.cursor() as cur:
        cur.execute(sql, params, prepare=PREPARE_RETRIEVAL)
        rows = cur.fetchall()
    return [
        ArmHit(message_id=mid, chunk_id=cid, chunk_table="message_chunks",
               arm_score=float(score), rank=int(rank))
        for mid, cid, score, rank in rows
    ]


def arm_vector_chunks(
    conn: psycopg.Connection,
    parsed: ParsedQuery,
    cfg: SearchConfig,
    query_vector: list[float],
    limit: int,
) -> list[ArmHit]:
    """Cosine-distance vector search over message_chunks.embedding_v1."""
    where_extra, where_params = _message_where(parsed)
    sql = f"""
        WITH ranked AS (
            SELECT mc.message_id, mc.id AS chunk_id,
                   1.0 - (mc.embedding_v1 <=> %s::halfvec) AS score
            FROM message_chunks mc JOIN messages m ON m.id = mc.message_id
            WHERE mc.embedding_v1 IS NOT NULL
            {where_extra}
            ORDER BY mc.embedding_v1 <=> %s::halfvec
            LIMIT %s
        )
        SELECT message_id, chunk_id, score,
               ROW_NUMBER() OVER (ORDER BY score DESC) FROM ranked
    """
    params: list[Any] = [query_vector, *where_params, query_vector, limit]
    # ef_search must be >= the LIMIT we want returned, otherwise HNSW
    # truncates the candidate set before our SELECT sees it.
    ef = _ef_search(cfg, limit)
    with conn.cursor() as cur:
        # SET LOCAL requires an open transaction. psycopg_pool connections
        # are non-autocommit by default; if you ever wrap this call in an
        # autocommit context, the SET silently has no effect.
        cur.execute(f"SET LOCAL hnsw.ef_search = {ef}")
        cur.execute(sql, params, prepare=PREPARE_RETRIEVAL)
        rows = cur.fetchall()
    return [
        ArmHit(message_id=mid, chunk_id=cid, chunk_table="message_chunks",
               arm_score=float(score), rank=int(rank))
        for mid, cid, score, rank in rows
    ]


def arm_vector_attachment_chunks(
    conn: psycopg.Connection,
    parsed: ParsedQuery,
    cfg: SearchConfig,
    qvec: list[float],
    limit: int,
) -> list[ArmHit]:
    """Arm 4 — vector cosine over attachment_chunks, JOINed to messages via
    JSONB containment on messages.attachments.

    Process:
        1. Rank attachment chunks by cosine distance from qvec using the HNSW
           index on attachment_chunks.embedding_v1. A wider candidate set of
           limit * 3 chunks is fetched first to give fan-out headroom — a
           single high-scoring chunk may expand to many messages, so the
           raw chunk count needed before fan-out capping is larger than limit.
        2. JOIN each matched chunk to every message that references the
           carrying blob. The join condition uses the JSONB @> containment
           operator on messages.attachments, which is accelerated by the GIN
           index (migration 0013). encode(sha256, 'hex') converts the BYTEA
           primary key to the hex string stored in the JSONB.
        3. Cap fan-out per chunk at cfg.arm4_fanout_cap using ROW_NUMBER()
           PARTITION BY chunk id, ordered by messages.date_sent DESC NULLS
           LAST so the most recent carriers win when fan-out exceeds the cap.
           This prevents a single popular blob (e.g. a newsletter PDF attached
           to hundreds of recipients) from monopolising the candidate budget.
        4. Apply Phase 1 filter SQL (account:, folder:, after:, before:,
           from:, to:, subject:, label:, has:attachment / has:no-attachment)
           and the query's exclusions via _message_where().
           Filters operate on the messages alias 'm', matching every other arm.
        5. Convert cosine distance [0, 2] to arm_score via 1.0 - dist,
           yielding a similarity-like value in [-1, 1]. RRF fusion uses only
           the rank order, not absolute scores, so the conversion is for
           interpretability rather than correctness.

    Returns up to `limit` ArmHits, each with chunk_table='attachment_chunks'
    and rank in [1, limit].
    """
    filter_sql, filter_params = _message_where(parsed)
    # Fetch 3x the requested limit of chunks before fan-out so that after
    # expanding each chunk to its carrying messages and applying the per-chunk
    # cap, there are still enough candidates to fill the output budget.
    chunk_limit = max(limit, 1) * cfg.arm4_chunk_prefetch_multiplier

    sql = f"""
    WITH ranked_chunks AS (
        SELECT c.id      AS chunk_id,
               c.sha256  AS chunk_sha256,
               c.embedding_v1 <=> %s::halfvec(768) AS dist
        FROM attachment_chunks c
        WHERE c.embedding_v1 IS NOT NULL
        ORDER BY c.embedding_v1 <=> %s::halfvec(768)
        LIMIT %s
    ),
    fanned AS (
        SELECT m.id                                              AS message_id,
               rc.chunk_id,
               rc.dist,
               ROW_NUMBER() OVER (
                   PARTITION BY rc.chunk_id
                   ORDER BY m.date_sent DESC NULLS LAST
               )                                                AS rn
        FROM ranked_chunks rc
        JOIN messages m
          ON {carries_document_sql("m", "rc.chunk_sha256")}
        WHERE TRUE
          {filter_sql}
    )
    SELECT message_id, chunk_id, dist
    FROM fanned
    WHERE rn <= %s
    ORDER BY dist
    LIMIT %s
    """

    params: list[Any] = [
        qvec, qvec, chunk_limit,
        *filter_params,
        cfg.arm4_fanout_cap, limit,
    ]

    # ef_search must be >= chunk_limit; otherwise HNSW returns fewer
    # candidates than the prefetch ORDER BY ... LIMIT expects, capping the
    # fan-out budget below what the caller actually requested.
    ef = _ef_search(cfg, chunk_limit)
    with conn.cursor() as cur:
        cur.execute(f"SET LOCAL hnsw.ef_search = {ef}")
        cur.execute(sql, params, prepare=PREPARE_RETRIEVAL)
        rows = cur.fetchall()

    out: list[ArmHit] = []
    for rank, (message_id, chunk_id, dist) in enumerate(rows, start=1):
        arm_score = float(1.0 - dist)
        out.append(
            ArmHit(
                message_id=message_id,
                chunk_id=chunk_id,
                chunk_table="attachment_chunks",
                rank=rank,
                arm_score=arm_score,
            )
        )
    return out
