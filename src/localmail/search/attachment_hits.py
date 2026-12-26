# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Why a date-sorted hit matched, when only its attachment did (#475).

The date walk returns no snippet. Once a keyword search reads attachment
text, a message can be on the page for a word that is in none of its
subject, body or file names, and an empty snippet then gives no hint why
it is there. ``fetch_attachment_only_matches`` finds, for one page of
hits, the ones that matched through an attachment alone and the chunk to
show for each.

Two statements per page of a text walk, the second only when the first
finds a candidate. The first lists the attachment entries of the page's
messages that do not match in themselves; the second runs the ranked
per-document match (``attachment_text_match``) over just those documents,
which ``attachment_chunks_blob_idx`` serves. A message that matches in its
body *and* in an attachment is a body match and is left alone, like every
other date-sorted hit.
"""
from __future__ import annotations

from dataclasses import dataclass

import psycopg

from localmail.search.arms import build_lexical_tsquery
from localmail.search.attachment_names import names_match_sql
from localmail.search.attachment_text_match import ranked_documents_sql
from localmail.search.query import ParsedQuery
from localmail.search.retrieval_plan import PREPARE_RETRIEVAL

#: A stored hash this module will look up: 64 lowercase hex characters, as
#: sync writes them. The column has no CHECK, so anything else is skipped
#: here, in SQL, before Python turns the text into bytes.
_SHA256_HEX_SQL = "'^[0-9a-f]{64}$'"

#: The rank weight for choosing between a message's documents. Only their
#: order matters here, so every label counts in full.
_FULL_WEIGHT = 1.0


@dataclass(frozen=True)
class AttachmentMatch:
    """The chunk that explains an attachment-only hit, and the name the
    message gives the document it belongs to (``None`` when the stored
    name is missing or not a string)."""
    chunk_id: int
    text: str
    filename: str | None


def _candidate_entries_sql(parsed: ParsedQuery) -> tuple[str, list[str]]:
    """The attachment entries, in stored order, of the messages in the one
    list parameter that do **not** match the query in themselves.

    Nothing here raises on a malformed column: a non-array expands to no
    entries, and ``->`` / ``->>`` on a non-object entry are NULL, which the
    hash test then drops.
    """
    tsq_sql, tsq_params = build_lexical_tsquery(
        parsed.free_text, parsed.expansion_terms
    )
    sql = f"""
        SELECT m.id, e.entry ->> 'sha256',
               CASE WHEN jsonb_typeof(e.entry -> 'filename') = 'string'
                    THEN e.entry ->> 'filename' END
        FROM messages m
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(m.attachments) = 'array'
                 THEN m.attachments ELSE '[]'::jsonb END
        ) WITH ORDINALITY AS e(entry, ord)
        WHERE m.id = ANY(%s)
          AND NOT (m.fts_v2 @@ {tsq_sql} OR {names_match_sql(tsq_sql)})
          AND jsonb_typeof(e.entry -> 'sha256') = 'string'
          AND e.entry ->> 'sha256' ~ {_SHA256_HEX_SQL}
        ORDER BY m.id, e.ord
    """
    return sql, [*tsq_params, *tsq_params, *tsq_params]


def fetch_attachment_only_matches(
    conn: psycopg.Connection, parsed: ParsedQuery, message_ids: list[int],
) -> dict[int, AttachmentMatch]:
    """For the messages of ``message_ids`` that match ``parsed`` through an
    attachment's text and not in themselves: the best chunk of the best
    matching document each carries.

    "Best" is the per-document score of ``ranked_documents_sql``; between
    two equal documents the one the message lists first wins, and its entry
    supplies the name. A message absent from the result either matches in
    itself or has no matching attachment.

    Applies no ACL: the caller passes ids it may read, in practice a page
    of hits its search already scoped (as ``Searcher.message_attachments``).
    Runs no statement without ids, or for a query with no positive term.
    """
    if not message_ids:
        return {}
    if ranked_documents_sql(parsed, weight=_FULL_WEIGHT, among=[]) is None:
        return {}
    entries_sql, entries_params = _candidate_entries_sql(parsed)
    with conn.cursor() as cur:
        cur.execute(entries_sql, [message_ids, *entries_params],
                    prepare=PREPARE_RETRIEVAL)
        entries = [(int(mid), bytes.fromhex(sha_hex), filename)
                   for mid, sha_hex, filename in cur.fetchall()]
        if not entries:
            return {}
        ranked = ranked_documents_sql(
            parsed, weight=_FULL_WEIGHT,
            among=sorted({sha for _, sha, _ in entries}))
        assert ranked is not None  # decided above, for the same query
        cur.execute(
            "SELECT d.sha256, d.score, d.chunk_id, c.text"
            f" FROM ({ranked[0]}) d"
            " JOIN attachment_chunks c ON c.id = d.chunk_id",
            ranked[1], prepare=PREPARE_RETRIEVAL)
        documents = {bytes(sha): (float(score), int(chunk_id), text)
                     for sha, score, chunk_id, text in cur.fetchall()}

    best: dict[int, tuple[float, AttachmentMatch]] = {}
    for mid, sha, filename in entries:  # in stored order per message
        document = documents.get(sha)
        if document is None:
            continue
        score, chunk_id, text = document
        if mid not in best or score > best[mid][0]:
            best[mid] = (score, AttachmentMatch(chunk_id, text, filename))
    return {mid: match for mid, (_, match) in best.items()}
