# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Search engine orchestrator + pure helpers (RRF, snippets).

Most of this module is the Searcher class (Tasks 14–19); this commit
introduces only the data shapes and rrf_fuse so later tasks can build on
top.
"""

from __future__ import annotations

import logging
import math
import re
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal

import httpx
import psycopg
from psycopg_pool import ConnectionPool

from localmail.config import SearchConfig
# Re-exported, not merely used: these four were defined here until #344 gave
# them a shared base, and `from localmail.search.searcher import ...` is how
# every caller and test already reaches them. The base itself is new, so it
# has no legacy path to keep alive — import it from `argument_errors`.
from localmail.search.argument_errors import (
    KeysetCursorUnusable,
    KeysetOrderMismatch,
    SortNotApplicable,
    SortOrderNotApplicable,
)
from localmail.search.embeddings import EmbeddingBackend
from localmail.search.hit_dates import fetch_local_dates
from localmail.search.page_cache import (
    CacheMissError, PageCache, PageOutOfPoolError,
)
from localmail.search.pool_entry import PoolEntry
from localmail.search.query import ParsedQuery, parse_query
from localmail.search.relevance_order import date_key, finite_scores, relevance_key
from localmail.search.reranker import Reranker
from localmail.search.retrieval_plan import (
    PREPARE_RETRIEVAL, apply_retrieval_settings,
)
from localmail.search.snippet_width import snippet_width_error
from localmail.search.rewrite_status import (
    APPLIED,
    FAILED,
    NOT_REQUESTED,
    RewriteNoteCode,
    RewriteStatus,
    classify_rewrite_failure,
    note_for_code,
)
from localmail.search.rewriter import QueryRewriter, RewriteParseError, apply_rewrite
from localmail.search.sort_axes import (
    DEFAULT_SORT,
    DEFAULT_SORT_ORDER,
    SortMode,
    SortOrder,
    is_rankable,
    ordering_pair_error,
    resolve_sort,
    sort_applicability_error,
    sort_membership_error,
    sort_order_applicability_error,
)
from localmail.search.keyset_walk import (
    KeysetWalk,
    keyset_walk_error,
    walk_for_text,
)
from localmail.search.date_keyset import (
    DATE_EXPR_SQL,
    DATE_ORDER_BY_SQL,
    UNDATED_TAIL_ONLY_SQL,
    compose_date_keyset_sql,
    keyset_clause,
    needs_undated_top_up,
)
from localmail.search.attachment_presence import EMBEDDED_ENTRY_SQL, HAS_ATTACHMENT_SQL
from localmail.search.text_filters import UNKNOWN_NAMES_SQL
from localmail.search.sender_identity import (
    SENDER_KEY_SQL, fetch_my_addresses, is_from_me,
)


def _msg_date(item: dict) -> datetime | None:
    """The hydrated row's ``COALESCE(internal_date, date_sent)``.

    Python's counterpart to ``date_keyset.DATE_EXPR_SQL``, and the one
    place the *argument order* is spelled on this side — ``or`` is exact
    here because a ``datetime`` is never falsy. Both consumers of a
    hydrated row's date go through it (``_date_sort_key`` and the rank
    branch of ``_build_results``), so a swap cannot reach one and miss the
    other. ``_fetch_sort_dates`` asks the same question of the database by
    composing ``DATE_EXPR_SQL`` itself.

    ``item.get("msg") or {}`` because a message deleted between retrieval
    and hydration leaves ``_hydrate`` with an empty dict for that row; it
    reads as undated, which is where ``relevance_key`` puts it anyway.
    """
    msg = item.get("msg") or {}
    return msg.get("internal_date") or msg.get("date_sent")


def _date_sort_key(item: dict) -> tuple[int, datetime]:
    """Key for ``COALESCE(internal_date, date_sent) DESC NULLS LAST``.

    **Unreachable.** ``Searcher.search``'s date-keyset branch takes
    ``sort="date"`` with non-blank free text and its blank-query branch
    takes every blank query, so the hybrid pool branch — the sole caller
    of ``_build_results`` with a ``sort`` other than the default, and the
    sole writer of the cached pool's ``sort`` — is reached only as
    ``rank`` + non-blank text. Pinned by
    ``tests/test_searcher_pool_sort_unreachable.py``.

    Kept rather than deleted because deleting is not what the sort_order
    change is for. Do **not** add ``sort_order`` handling here "for
    symmetry": it would be tested against a branch that never runs.

    The two rules it is built from are **not** dead, and are shared rather
    than restated: ``_msg_date`` for which column wins, and
    ``relevance_order.date_key`` for where an undated row goes. The rank
    path's tiebreak uses both, so this branch cannot drift away from the
    live one. Note the *live* date walk states the same NULLS-LAST rule
    independently, in SQL (``date_keyset.DATE_ORDER_BY_SQL``); the two are
    bound by ``test_relevance_order.py``'s differential test, not by
    sharing an implementation.
    """
    return date_key(_msg_date(item))


# `CASE` guards both functions that raise on malformed input: the column has
# no CHECK (see `attachment_presence`), and `decode` raises on non-hex. A
# non-object entry is kept (all NULL) so list positions stay the attachment
# indexes, and a non-string name or hash reads as NULL, not as its JSON text.
_MESSAGE_ATTACHMENTS_SQL = f"""
SELECT m.id,
       CASE WHEN jsonb_typeof(e.att -> 'filename') = 'string'
            THEN e.att ->> 'filename' END,
       CASE WHEN jsonb_typeof(e.att -> 'sha256') = 'string'
            THEN e.att ->> 'sha256' END,
       b.mime_type, b.size_bytes, {EMBEDDED_ENTRY_SQL}
FROM messages m
CROSS JOIN LATERAL jsonb_array_elements(
    CASE WHEN jsonb_typeof(m.attachments) = 'array'
         THEN m.attachments ELSE '[]'::jsonb END
) WITH ORDINALITY AS e(att, ord)
LEFT JOIN attachment_blobs b ON b.sha256 = CASE
    WHEN e.att ->> 'sha256' ~ '^[0-9a-fA-F]{{64}}$'
    THEN decode(e.att ->> 'sha256', 'hex') END
WHERE m.id = ANY(%s)
ORDER BY m.id, e.ord
"""


def _ordered_pool(
    hydrated: list[dict], scores: list[float], sort: SortMode,
) -> list[tuple[dict, float]]:
    """The cached pool in served order: what ``_build_results`` pages over.

    Shared with ``Searcher.grow_pool``, which must know which rows earlier
    pages already served so the grown pool does not serve them again (#426).
    """
    if sort == "date":
        return sorted(
            zip(hydrated, scores, strict=True),
            key=lambda x: _date_sort_key(x[0]), reverse=True,
        )
    # Equal relevance orders newest first. The score still leads — the date
    # is a tiebreak, not the sort — and `message_id` closes the date's own
    # ties so the page is reproducible. The same key function as the pool
    # cut in `_cut_pool`, reading its date through the same `_msg_date`, or
    # the rule would hold for the page and not for what reached it. The
    # `score` axis differs by design: the cut can only know the RRF score,
    # since the rerank necessarily runs after it.
    return sorted(
        zip(hydrated, scores, strict=True),
        key=lambda x: relevance_key(
            score=x[1],
            when=_msg_date(x[0]),
            message_id=x[0]["fused"].message_id,
        ),
        reverse=True,
    )


# The date-ordered walk's SQL rules moved to ``search/date_keyset.py``
# when #323 made the walk a two-query operation — see that module. These
# two names stay bound here because they are what this file (``_keyset_clause``)
# and the plan-regression tests reach for; they are the same objects, not a
# second authority. A third alias, ``_DATE_EXPR_SQL``, was bound here with no
# reader anywhere and is gone — tests import ``DATE_EXPR_SQL`` from
# ``date_keyset`` directly, which is where an alias-free name belongs.
_DATE_ORDER_BY_SQL = DATE_ORDER_BY_SQL
_keyset_clause = keyset_clause


# No account has a non-positive id (serial PKs start at 1), so an
# `account_id = ANY(ARRAY[_NO_ACCOUNT_SENTINEL])` clause matches nothing.
# Deliberately a SQL-level sentinel rather than an early "empty page" return:
# it guarantees the clause is emitted no matter which retrieval branch runs,
# and every branch already returns its own SearchPage shape (pool token vs
# keyset vs neither). The cost is one wasted query embedding on a path that
# is unreachable via `run_search` (which short-circuits an empty intersection
# in `_scope_filters_by_acl`) and otherwise only reached by a CLI typo.
_NO_ACCOUNT_SENTINEL = -1


def _clamp_account_ids_to_acl(
    parsed: ParsedQuery, allowed_account_ids: list[int] | None
) -> ParsedQuery:
    """Force ``parsed.filters.account_ids`` to a subset of the caller's ACL.

    The API/MCP layers express the per-user ACL by injecting ``account_id:``
    tokens into the query string, but a caller can smuggle *additional*
    ``account_id:`` tokens through the free-text query — ``parse_query`` unions
    every ``account_id:`` token (whatever its origin) into one list, which
    OR-widens the ``m.account_id = ANY(...)`` predicate past the ACL. Applying
    the intersection here — unconditionally, after parsing and any smart
    rewrite, before retrieval and before the pool is cached — makes the ACL a
    hard bound no DSL token can escape. An empty intersection collapses to a
    sentinel that matches no account (an empty list is falsy in ``_filter_sql``
    and would otherwise drop the clause entirely, meaning "all accounts").

    ``allowed_account_ids=None`` means "no ACL to apply" and returns ``parsed``
    untouched — CLI / local callers keep full DSL power. An *empty* list is a
    real (if degenerate) ACL granting nothing, and collapses to the sentinel.

    The sibling ``filters.accounts`` (ids resolved from ``account:NAME``) needs
    no clamp: ``_filter_sql`` emits it as its own ``AND`` clause, so it can only
    intersect with this one, never widen it.
    """
    if allowed_account_ids is None:
        return parsed
    allowed = set(allowed_account_ids)
    current = parsed.filters.account_ids
    clamped = sorted(set(current) & allowed) if current else sorted(allowed)
    if not clamped:
        clamped = [_NO_ACCOUNT_SENTINEL]
    return replace(parsed, filters=replace(parsed.filters, account_ids=clamped))


log = logging.getLogger("localmail.search.searcher")


def _my_addresses(parsed: ParsedQuery) -> tuple[str, ...]:
    """The "me" addresses ``Searcher.search`` resolved onto ``parsed``.

    Raises when they are missing rather than reading that as "nobody": every
    hit would then say ``from_me: false``, which looks like an answer (#493).
    """
    addresses = parsed.filters.my_addresses
    if addresses is None:
        raise RuntimeError(
            "from_me: my_addresses is unresolved on this query;"
            " Searcher.search resolves it before any hit is built"
        )
    return addresses


def _safe_rerank(
    reranker: Reranker,
    query: str,
    snippets: list[str],
    *,
    fallback: list[float],
) -> list[float]:
    """Call the reranker, degrading if it raises or returns a value that
    has no place in a sort key.

    A reranker that *raises* (missing model file, OOM, a length its own
    validation rejects) should not turn a search into a 500 — the
    RRF-fused scores from the retrieval arms are usable on their own. The
    failure is logged as a WARNING so ops sees the degraded quality.

    Two guards, at two granularities, because the failures differ. A raise
    says the reranker is unusable, so the **whole batch** degrades. A
    non-finite *value* says one score is unusable, so only that **row**
    does — discarding the scores the model got right would be a worse
    answer than the one bad number. The value guard is
    ``relevance_order.finite_scores``, which owns the reasoning: a NaN in
    ``relevance_key``'s first slot makes the comparator inconsistent and
    silently reorders rows whose own scores were fine (#361), and the
    substitute has to come from the batch's own scores because a fused RRF
    value is not on the cross-encoder's scale.

    The value guard sits **outside** the ``try`` on purpose. Its raises —
    a length mismatch and a non-numeric score — are both already hard
    failures downstream in ``_build_results``, at the strict ``zip`` and
    at the ``sorted`` respectively; catching them here would quietly
    convert an existing loud failure into a degrade, which is a different
    fix for a different problem. So a genuinely malformed *shape* still
    surfaces, and only a well-formed list of unusable numbers degrades.

    **Neither WARNING is throttled, and #267's rule deliberately does not
    transfer here.** ``failure_pacing`` exists because ``embed_worker``'s
    repetition is *machine*-paced — a broken backend is retried once per
    poll interval forever, with nobody asking — and because each report
    costs a traceback. This is *demand*-paced: one line per fresh ranked
    search, none on a continuation page, so the rate is bounded by user
    activity; each line reports a **distinct** event (a different pool, a
    different page, a different caller), where #267 suppresses re-reports
    of one continuing incident; and there is no traceback to pay for.
    Suppressing here would mean a specific user's specific search was
    degraded with nothing said, which is the failure class #216, #251 and
    #266 are all instances of.
    """
    named = getattr(reranker, "model", type(reranker).__name__)
    try:
        raw = reranker.rerank(query, snippets)
    except Exception as exc:
        log.warning(
            "reranker %r raised %s: %s — falling back to fused RRF scores",
            named, type(exc).__name__, exc,
        )
        # A fresh list, so this function has one aliasing contract rather
        # than two — the rule `finite_scores` states for its own returns.
        return list(fallback)
    checked = finite_scores(raw, fallback=fallback)
    if checked.replaced:
        # `replaced == len(scores)` is not a second reading of the rule —
        # it is how the caller tells which of the two things `finite_scores`
        # documents actually happened, and they need different words.
        # Nested under `if checked.replaced` so an empty pool, where the
        # two counts are equally zero, says nothing at all.
        if checked.replaced == len(checked.scores):
            # No count here on purpose: `replaced` means "entries of the
            # returned list that are substitutes", which on this branch is
            # every row, and quoting it as a non-finite count would be
            # wrong on the float-floor path `finite_scores` documents.
            log.warning(
                "reranker %r returned no usable ordering for this page — "
                "falling back to fused RRF scores",
                named,
            )
        else:
            log.warning(
                "reranker %r returned %d non-finite score(s) of %d — "
                "ranking those rows below every row it did score",
                named, checked.replaced, len(checked.scores),
            )
    return checked.scores


@dataclass(frozen=True)
class ArmHit:
    """One hit from one retrieval arm."""
    message_id: int
    chunk_id: int | None  # None for Arm 1 (whole-message BM25)
    chunk_table: Literal["message", "message_chunks", "attachment_chunks"]
    arm_score: float
    rank: int  # 1-based, within the arm


@dataclass(frozen=True)
class FusedHit:
    """Post-RRF hit, deduplicated to one row per message_id."""
    message_id: int
    best_chunk_id: int | None
    best_chunk_table: Literal["message", "message_chunks", "attachment_chunks"]
    rrf_score: float
    contributing_arms: list[int] = field(default_factory=list)


def rrf_fuse(arms: list[list[ArmHit]], k: int) -> list[FusedHit]:
    """Reciprocal Rank Fusion across N arms.

    Contribution of arm i to (message_id, chunk_id) is 1 / (k + rank).
    Output is one FusedHit per message_id, keeping the chunk whose own
    single-arm contribution is largest (so the snippet later comes from
    the chunk that 'earned' the rank). Sorted by descending rrf_score.

    Note on the winner-chunk pick: Arm 1 (whole-message BM25) contributes
    `(message_id, chunk_id=None)`; Arms 2/3 contribute `(message_id, chunk_id=X)`.
    When Arm 1 dominates the score for a message, `best_chunk_id` will be
    None and the snippet path falls back to `messages.body_text`. That's
    fine for header-driven hits but means a chunk-level match might be
    displayed with the leading body window rather than its own chunk text;
    re-ranking still considers all hydrated candidates.

    `k` is the standard RRF dampening constant (default 60).
    """
    # Per-message aggregated score + per-chunk contributions (for winner pick)
    agg: dict[int, dict] = {}
    for arm_idx, arm in enumerate(arms):
        for hit in arm:
            entry = agg.setdefault(hit.message_id, {
                "score": 0.0,
                "arms": set(),
                "chunks": {},  # (chunk_id, chunk_table) -> best contribution
            })
            contrib = 1.0 / (k + hit.rank)
            entry["score"] += contrib
            entry["arms"].add(arm_idx)
            chkey = (hit.chunk_id, hit.chunk_table)
            if contrib > entry["chunks"].get(chkey, 0.0):
                entry["chunks"][chkey] = contrib

    out: list[FusedHit] = []
    for mid, entry in agg.items():
        (best_cid, best_table), _ = max(entry["chunks"].items(), key=lambda kv: kv[1])
        out.append(FusedHit(
            message_id=mid,
            best_chunk_id=best_cid,
            best_chunk_table=best_table,
            rrf_score=entry["score"],
            contributing_arms=sorted(entry["arms"]),
        ))
    # `message_id` breaks the tie. Two messages hit at the same rank in
    # different arms score identically, and the order used to come from
    # `agg` insertion order — i.e. which arm was walked first — so passing
    # the same arms the other way round silently reversed them.
    #
    # This is deterministic, not date-correct: fusion is pure and has no
    # connection, and every hit here is a bare `message_id`. The date
    # ordering is applied by `_cut_pool`, where there is one.
    #
    # It is **defence in depth, not a stage the page depends on**: both
    # `_cut_pool` and `_build_results` re-sort on `relevance_key`, which is
    # a total order here because this function emits one hit per
    # `message_id` — so this order cannot reach a caller of
    # `Searcher.search`. It is what makes `rrf_fuse` well defined for its
    # direct callers and its own tests. `relevance_order`'s docstring says
    # why that distinction is kept rather than blurred.
    #
    # NOTE the winner-chunk `max()` above is *not* covered by this and
    # still resolves an exact tie by arm order, which is observable (it
    # picks the snippet). Tracked separately; see #360.
    out.sort(key=lambda h: (h.rrf_score, h.message_id), reverse=True)
    return out


_WORD = re.compile(r"\w+", re.UNICODE)


def make_snippet(chunk_text: str, query_terms: list[str], width: int) -> str:
    """Return a ~`width`-char window around the strongest query-term match.

    - If chunk is shorter than width, returned in full.
    - If no query term matches, returns the leading window.
    - Match is case-insensitive, word-boundary-aware.
    """
    if not chunk_text:
        return ""
    if len(chunk_text) <= width:
        return chunk_text

    best_pos: int | None = None
    lowered = chunk_text.lower()
    for term in query_terms:
        if not term:
            continue
        idx = lowered.find(term.lower())
        if idx != -1 and (best_pos is None or idx < best_pos):
            best_pos = idx
    if best_pos is None:
        # Leading window, snapped to word boundary
        cut = chunk_text[:width]
        m = list(_WORD.finditer(cut))
        if m and m[-1].end() < len(cut):
            cut = cut[: m[-1].end()]
        return cut

    half = width // 2
    start = max(0, best_pos - half)
    end = min(len(chunk_text), start + width)
    snippet = chunk_text[start:end]
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(chunk_text) else ""
    return f"{prefix}{snippet}{suffix}".strip()


@dataclass(frozen=True)
class SearchResult:
    """One ranked search hit, with the snippet that earned the rank.

    ``internal_date`` is the IMAP server's INTERNALDATE — when the email
    actually arrived at the mailbox. The wire "date" the GUI displays is
    ``COALESCE(internal_date, date_sent)``, matching the sort key used by
    every recent-mail / sort=date code path. Keeping both columns on the
    result lets callers that need the header ``Date:`` separately still
    reach it.
    """
    message_id: int
    account_id: int
    rank: int
    score: float
    rrf_score: float
    subject: str | None
    from_addr: str | None
    from_name: str | None
    date_sent: datetime | None
    internal_date: datetime | None
    snippet: str
    snippet_source: Literal["header", "body", "attachment"]
    attachment_filename: str | None
    #: Whether the *message* carries attachments (``HAS_ATTACHMENT_SQL``),
    #: whatever matched. Defaultless, so no construction site can report
    #: ``False`` by forgetting it. #364's flag was wrong for a different
    #: reason: it was derived from ``attachment_filename``, the matched
    #: chunk's source.
    has_attachments: bool
    #: Whether the sender's address is one of the caller's accounts'
    #: (``sender_identity``, #493). It repeats the ``From:`` header and
    #: proves nothing. Defaultless for ``has_attachments``' reason.
    from_me: bool
    matched_chunk_id: int | None
    matched_chunk_table: Literal["message", "message_chunks", "attachment_chunks"]


@dataclass(frozen=True)
class KeysetCursor:
    """Keyset position for the date-ordered keyset search path.

    Mirrors ``api.browse_cursor.BrowseCursor`` but lives in the search
    layer so that ``Searcher`` does not depend on ``api/``. The api layer
    converts between this and the wire encoding (base64 of ``ts|id``,
    behind a prefix that carries ``order``).
    """
    ts: datetime | None
    id: int
    #: The direction the walk that minted this position was running in.
    #:
    #: **No default**, deliberately. The position alone is meaningless
    #: without it: ``(ts, id)`` says where the previous page stopped, and
    #: only the direction says which way the next one continues. While this
    #: field did not exist, ``Searcher.search`` paired a directionless
    #: cursor with a ``sort_order`` that defaults to ``"desc"``, so an
    #: ascending walk paged without restating the order silently reversed —
    #: page 2 re-emitted a row the caller already held, then ran off the
    #: end.
    #:
    #: #322 had guarded only the *writing* half, and only by discipline:
    #: ``encode_keyset_cursor`` took the direction as a required second
    #: argument, so the api layer had to supply one — but it supplied it
    #: from its own resolved plan rather than from the walk, which was
    #: correct only for as long as the two could not disagree. Carrying it
    #: as a field closes both halves at once: the encoder now reads it off
    #: the cursor and has no second argument to get wrong, and a position
    #: can no longer reach the Searcher without the sense to read it in.
    #: Minting beside matching, the call ``blob_temps.py`` and
    #: ``sweep_pacing.py`` already make.
    order: SortOrder
    #: Which of the two walks minted this position (#326).
    #:
    #: **No default**, for the reason ``order`` has none. The text walk
    #: rebuilds its FTS predicate from the query the caller re-sends on
    #: every page; the archive walk has none to rebuild. Without this
    #: field the two were indistinguishable on the wire, so paging a text
    #: search with the query left out — the mistake ``docs/mcp-usage.md``
    #: exists to prevent — was served silently as the next page of the
    #: whole archive. Stamped in ``_date_keyset_search`` from
    #: ``keyset_walk.walk_for_text``, the same call that picks the branch,
    #: so a cursor cannot claim a walk its query did not take.
    walk: KeysetWalk


@dataclass(frozen=True)
class SearchPage:
    """One page of results plus pagination metadata.

    ``next_keyset`` is set on the date-ordered keyset walk — reached by a
    resolved ``sort="date"``, which covers a stated one with free text and
    any query with no free text at all (such a query resolves to ``date``
    whatever was stated, and a stated ``"rank"`` for it is refused rather
    than dropped — #324). The hybrid pool path keeps ``next_keyset=None``
    and continues to use ``search_token`` + page.
    """
    results: list[SearchResult]
    page: int
    page_size: int
    pool_size: int
    candidates_per_arm: int
    has_more_in_pool: bool
    can_grow_pool: bool
    search_token: str | None
    query: ParsedQuery
    timing_ms: dict[str, float]
    #: The ordering that actually produced ``results`` — the resolution of
    #: the caller's ``sort``, not the request (#345). Since #324 the two
    #: differ for a query with no free text, which is served ``date``
    #: whatever was asked for; nothing on the wire said so, so the GUI's
    #: radio asserted an ordering that was not in effect.
    #:
    #: **No default**, for the reason ``KeysetCursor.order`` has none: it is
    #: stamped by the branch that produced the rows, so a construction site
    #: cannot claim ``rank`` for a date page by forgetting to write it. It
    #: is declared ahead of the defaulted fields for that reason alone.
    sort_applied: SortMode
    #: Whether this query had anything for the hybrid pool to rank against
    #: (#353) — ``sort_axes.is_rankable`` of the query that produced the
    #: rows, which is the same reading ``resolve_sort`` turns into
    #: ``sort_applied``.
    #:
    #: Not recoverable from ``sort_applied``: a stated ``date`` is honoured
    #: for any query, so ``sort_applied == "date"`` covers both "nothing to
    #: rank" and "rank was available and not chosen". The GUI inferred the
    #: first from the second and re-enabled Relevance on unrankable queries.
    #:
    #: **No default**, for the reason ``sort_applied`` has none — and here
    #: a default would be actively wrong at one site:
    #: ``api.search._empty_grown_page`` builds ``query=parse_query("")`` as
    #: a stand-in for an exhausted pool, so this cannot be a property
    #: derived from ``query`` either. It is stamped, from the pool's own
    #: metadata there and from the branch's own parse everywhere else.
    rankable: bool
    next_keyset: KeysetCursor | None = None
    rewrite_status: RewriteStatus = NOT_REQUESTED
    rewrite_note: str | None = None
    rewrite_note_code: RewriteNoteCode | None = None

    def __post_init__(self) -> None:
        # The library/CLI half of #356; ``search_response`` is the wire half.
        pair_error = ordering_pair_error(
            sort=self.sort_applied, rankable=self.rankable)
        if pair_error is not None:
            raise ValueError(pair_error)


@dataclass(frozen=True)
class PoolMetadata:
    """Public-shape introspection of a cached rerank pool.

    Returned by :meth:`Searcher.get_pool_metadata` so callers can decide
    whether to grow the pool further without reaching into the cache's
    ``PoolEntry`` (#328). Stable across future cache refactors.
    """
    candidates_per_arm: int
    page_size: int
    rerank_pool_size: int
    pool_size: int
    # The sort this pool was built with. ``continue_page`` serves it whatever
    # a later request asks for, so the api/ layer needs it to tell a caller
    # their stated sort is not the one they will get (rather than not telling
    # them). No default: an unstated one here would read as "rank" for a pool
    # that is not, which is the silence this field exists to end.
    sort: SortMode
    # The direction this pool was built with, recorded beside ``sort`` and
    # for the same reason. Pool cursors are only minted on the rank branch,
    # where "asc" is refused — so a pool carrying "asc" is unreachable
    # today. Recorded anyway rather than assumed: encoding the invariant in
    # the reader is what makes a future dispatch change silently wrong.
    # No default, for the reason ``sort`` has none.
    sort_order: SortOrder
    # Whether the query this pool was built from could be ranked. Always
    # ``True`` — a pool is only minted on the rank branch, which
    # ``resolve_sort`` cannot reach without free text — but derived from the
    # pool's own parsed query rather than written as that invariant, so the
    # reader cannot outlive it. ``_empty_grown_page`` is the consumer: it
    # stands in for a page of this pool and has no query of its own.
    rankable: bool

    def __post_init__(self) -> None:
        # Same rule as ``SearchPage``'s (#356): a pool is minted only on the
        # rank branch, so ``rank`` with ``rankable=False`` is a builder bug.
        pair_error = ordering_pair_error(sort=self.sort, rankable=self.rankable)
        if pair_error is not None:
            raise ValueError(pair_error)


class Searcher:
    """Orchestrates the hybrid search pipeline.

    Created once per process and reused — holds long-lived backend handles
    and the page cache. Methods:
      - search(query, ...) -> SearchPage  (the entry point)
      - continue_page(token, page) -> SearchPage  (Task 16)
      - grow_pool(token, candidates_per_arm, page=) -> SearchPage  (Task 16)
    """

    def __init__(
        self,
        pool: ConnectionPool,
        cfg: SearchConfig,
        embeddings: EmbeddingBackend,
        reranker: Reranker | None,
        rewriter: QueryRewriter | None = None,
    ) -> None:
        self._pool = pool
        self._cfg = cfg
        self._embeddings = embeddings
        self._reranker = reranker
        self._rewriter = rewriter
        self._cache: PageCache[PoolEntry] = PageCache(
            maxsize=cfg.page_cache_size, ttl_s=cfg.page_cache_ttl_s,
            value_type=PoolEntry)
        self._lang_warning_emitted = False

    @property
    def config(self) -> SearchConfig:
        """Read-only view of the search configuration this Searcher was built with.

        Lets the api/ layer make grow-pool cap decisions without reaching
        into ``self._cfg``. The returned object is the same instance held
        internally; do not mutate it (``SearchConfig`` is a pydantic model
        and treats writes as ad-hoc, not as a reconfiguration signal).
        """
        return self._cfg

    @property
    def smart_available(self) -> bool:
        """True when a query rewriter is wired, so ``search(smart=True)`` will
        run instead of raising. The public boundary the api/ layer uses to
        decide whether a requested smart rewrite is possible — never reach into
        ``searcher._rewriter`` (see #71)."""
        return self._rewriter is not None

    def message_attachments(
        self, message_ids: list[int],
    ) -> dict[int, list[dict[str, Any]]]:
        """Every attachment each message carries, in stored order (#426).

        Entries have the ``GET /v1/messages/{id}`` shape: ``filename``,
        ``sha256``, ``content_type``, ``size`` (the last two ``None`` when no
        blob row matches) and ``embedded``. A message with none maps to ``[]``.
        One query.

        Applies no ACL: the caller must pass only ids it may read — in
        practice a page of hits, which the search that produced them has
        already scoped. A malformed stored entry (the column has no CHECK)
        keeps its position as an entry of ``None``s, not embedded, so entry
        *i* is still ``/v1/messages/{id}/attachments/{i}``, rather than
        failing the page.
        """
        out: dict[int, list[dict[str, Any]]] = {mid: [] for mid in message_ids}
        if not message_ids:
            return out
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(_MESSAGE_ATTACHMENTS_SQL, (message_ids,))
            for mid, filename, sha, mime, size, embedded in cur.fetchall():
                out[mid].append({"filename": filename, "sha256": sha,
                                 "content_type": mime, "size": size,
                                 "embedded": embedded})
        return out

    def message_local_dates(
        self, message_ids: list[int],
    ) -> dict[int, str | None]:
        """Each message's ``Date:`` on the sender's clock (#426); see
        ``search.hit_dates``. Applies no ACL, like ``message_attachments``."""
        with self._pool.connection() as conn:
            return fetch_local_dates(conn, message_ids)

    def get_pool_metadata(
        self, search_token: str, *, user_id: int | None = None,
    ) -> PoolMetadata | None:
        """Inspect the cached pool for ``search_token`` without consuming it.

        Returns a :class:`PoolMetadata` snapshot on hit; returns ``None``
        on cache miss, TTL expiry, or when ``user_id`` does not match the
        pool's owner (same scoping rule as :meth:`continue_page` /
        :meth:`grow_pool`). ``user_id=None`` bypasses the owner check.

        The api/ layer calls this from its grow-pool transparent recovery
        path when ``continue_page`` raises ``PageOutOfPoolError``: it needs
        the current ``candidates_per_arm`` to decide whether to double the
        pool (and the cached ``page_size`` for the "at cap" sentinel page).
        Keeping this on Searcher means the cache's ``PoolEntry`` can
        evolve without breaking that recovery path (issue #71).
        """
        try:
            entry = self._cache.get(search_token)
        except CacheMissError:
            return None
        if user_id is not None and entry.user_id != user_id:
            return None
        return PoolMetadata(
            candidates_per_arm=entry.candidates_per_arm,
            page_size=entry.page_size,
            rerank_pool_size=entry.rerank_pool_size,
            pool_size=len(entry.hydrated),
            sort=entry.sort,
            sort_order=entry.sort_order,
            rankable=is_rankable(free_text=entry.parsed.free_text),
        )

    def _maybe_warn_unpopulated_body_lang(
        self, conn: psycopg.Connection, parsed: ParsedQuery,
    ) -> None:
        """One-shot warning when `lang:` filters target an empty body_lang column.

        Migration 0015 adds `messages.body_lang`; the embed worker populates
        it lazily and `localmail lang-backfill` drains the existing archive.
        A user running `lang:de` against an unpopulated column gets zero
        results with no hint as to why; this nudge tells them exactly that.
        The probe uses the partial index so cost is O(1).
        """
        if self._lang_warning_emitted:
            return
        wanted = bool(parsed.filters.languages)
        if not wanted and not any(e.op == "lang" for e in parsed.filters.excluded):
            return
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM messages WHERE body_lang IS NOT NULL LIMIT 1")
            if cur.fetchone() is None:
                log.warning(
                    "search: `lang:` filter present but messages.body_lang is "
                    "not populated for any row; %s. "
                    "Run `localmail lang-backfill` to populate the column.",
                    "query will return 0 hits" if wanted
                    else "`-lang:` excludes nothing",
                )
        self._lang_warning_emitted = True

    def _resolve_account_names(self, conn: psycopg.Connection, parsed: ParsedQuery) -> ParsedQuery:
        self._warn_unknown_excluded_names(conn, parsed)
        if not parsed.filters.account_names:
            return parsed
        with conn.cursor() as cur:
            cur.execute(
                "SELECT name, id FROM accounts WHERE name = ANY(%s)",
                (parsed.filters.account_names,),
            )
            found: dict[str, int] = dict(cur.fetchall())
        unknown = [n for n in parsed.filters.account_names if n not in found]
        if unknown:
            log.warning(
                "search: account name(s) %s do not exist; matching no rows for that filter",
                unknown,
            )
        # Every name unknown -> [] would be falsy in `_filter_sql`, dropping the
        # clause and matching *every* account: the opposite of the warning we
        # just logged. Same empty-list trap as the ACL clamp, same sentinel.
        ids = list(found.values()) or [_NO_ACCOUNT_SENTINEL]
        return replace(parsed, filters=replace(parsed.filters, accounts=ids))

    def _warn_unknown_excluded_names(
        self, conn: psycopg.Connection, parsed: ParsedQuery,
    ) -> None:
        """Say so when ``-account:``, ``-folder:`` or ``-label:`` names
        nothing (#498).

        A typo, or ``-folder:Trash`` where Gmail has ``[Gmail]/Trash``, leaves
        the answer whole, which looks like success. Logged, not refused: a
        refusal would tell an API user which names exist.
        """
        for op, sql in UNKNOWN_NAMES_SQL.items():
            names = [e.value for e in parsed.filters.excluded if e.op == op]
            if not names:
                continue
            unknown = sorted({str(row[0]) for row in conn.execute(sql, (names,))})
            if unknown:
                log.warning(
                    "search: %s name(s) %s do not exist; excluding nothing for"
                    " that filter", op, unknown)

    def _resolve_my_addresses(
        self, conn: psycopg.Connection, parsed: ParsedQuery,
        allowed_account_ids: list[int] | None,
    ) -> ParsedQuery:
        """Record whose addresses are "me" for this caller on ``parsed``.

        Done for every search, filtered or not: each hit's ``from_me`` reads
        it. The resolved query is what the pool caches, so continuation
        pages and a grown pool keep the first page's answer (#493).
        """
        addresses = fetch_my_addresses(
            conn, allowed_account_ids=allowed_account_ids)
        return replace(
            parsed, filters=replace(parsed.filters, my_addresses=addresses))

    def _date_keyset_search(
        self,
        conn: psycopg.Connection,
        parsed: ParsedQuery,
        page_size: int,
        keyset: KeysetCursor | None,
        order: SortOrder,
        *,
        snippet_width: int,
    ) -> tuple[list[SearchResult], KeysetCursor | None]:
        """Date-ordered keyset walk, ORDER BY COALESCE(internal_date,
        date_sent) per ``order`` (see ``date_keyset.DATE_ORDER_BY_SQL``).
        Returns (results, next_keyset_or_None).

        **A hit carries a snippet only when an attachment alone matched**
        (#475). This walk shows no snippet, but a message found by a word
        in its PDF would then give no hint why it is on the page; such a
        hit gets its matching chunk (``attachment_hits``), sized by
        ``snippet_width``, with ``snippet_source="attachment"``, the file's
        name and the chunk id. ``snippet_width`` is keyword-only with no
        default for the reason ``_build_results``' is.

        **Two queries, not one, on a descending continuation** (#323).
        The dated predicate is a row comparison so Postgres composes it
        as an ``Index Cond``; that spelling cannot carry the undated
        block, which is topped up by a second statement when the first
        comes back short. Both are composed from the same emitter, so
        there is no second SQL shape to drift against.

        Serves two intents that turned out to be one query. With non-empty
        free text this is the Gmail-style lexical walk: every message whose
        FTS matches, keyset paginated. With a blank query it is the
        "show me my mail" walk: every message, filtered and paginated the
        same way. The FTS predicate is the *only* difference between them —
        this used to be two methods (``_lexical_date_search`` and
        ``_list_recent_messages``, the latter unpaginated) that were
        otherwise identical in SELECT list, ORDER BY, and filter
        composition.

        Why the lexical case bypasses the hybrid pool: with the hybrid
        pipeline a query like "e-ticket" returns at most
        ``rerank_pool_size`` candidates fused across the four arms, then
        date-sorted. Users with dozens of recent e-tickets only see a
        handful — and before #426 grow_pool's "load more" re-ranked the same
        top-K with overlap, so it appeared to find nothing new. (It now
        leaves served rows out, but each grow still costs a full retrieval
        and stops at ``candidates_per_arm_max``.) This walk bypasses both
        bounds: there is no pool cap and the cursor walks the (ts, id)
        keyspace, so the user can scroll back arbitrarily far.

        Uses the same ``messages.fts_v2`` column (plus attachment file
        names, #426, and attachment text per document, #475) and the shared
        ``build_lexical_tsquery`` matcher as ``arm_bm25_messages`` so recall is
        identical for the lexical case — including ``--smart`` expansion terms,
        which OR into the FTS match here exactly as they do in the hybrid arms.
        Structured filters
        (account_ids, folder_ids, from/to/subject substrings, date
        ranges, has_attachment, lang) and the query's ``-word`` exclusions
        flow through ``_message_where`` either way — the exclusions again
        here so an OR-ed expansion term cannot bring an excluded word back.
        """
        # Lazy, like the arms: both modules import this one.
        from localmail.search import attachment_hits
        from localmail.search.arms import _message_where, message_text_match_sql

        apply_retrieval_settings(conn)
        where_extra, where_params = _message_where(parsed)
        match_params: list[Any] = []
        # One call decides both which branch runs and what the cursor
        # records, so the two cannot disagree (#326).
        walk = walk_for_text(parsed.free_text)
        if walk == "text":
            # The message, its file names (#426) or the text of a document
            # it carries (#475).
            match_clause, match_params = message_text_match_sql(parsed)
        else:
            # No free text: the walk is over the whole (filtered) archive.
            # This is the branch that used to be _list_recent_messages, which
            # was this query minus the FTS predicate and minus the cursor.
            match_clause = "TRUE"
        # Fetch one extra row to detect "more pages remain" without a COUNT.
        fetch_limit = page_size + 1

        def fetch(cursor_sql: str, cursor_params: list[Any],
                  limit: int) -> list[tuple[Any, ...]]:
            """One page-fetching round trip, composed from the one emitter."""
            sql = compose_date_keyset_sql(
                where=f"{match_clause} {cursor_sql} {where_extra}", order=order,
            )
            with conn.cursor() as cur:
                cur.execute(sql, [*match_params, *cursor_params,
                                  *where_params, limit],
                            prepare=PREPARE_RETRIEVAL)
                return list(cur.fetchall())

        cursor_sql: str = ""
        cursor_params: list[Any] = []
        if keyset is not None:
            cursor_sql, cursor_params = _keyset_clause(keyset)
        rows = fetch(cursor_sql, cursor_params, fetch_limit)

        # #323: the descending dated predicate is a row comparison, which
        # cannot admit the undated block — ``ROW(NULL, id) < ROW(…)`` is
        # NULL. Those rows are reached here instead, in the same response,
        # so the caller never sees a short page while a full one was
        # available and the dated→undated transition costs no extra round
        # trip. Exactly what ``api.browse.list_messages`` does for #75.
        if needs_undated_top_up(keyset=keyset, rows_returned=len(rows),
                                fetch_limit=fetch_limit):
            rows += fetch(UNDATED_TAIL_ONLY_SQL, [], fetch_limit - len(rows))

        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        # Only a text walk has a match to explain, and only a page with
        # hits has anyone to explain it to (#475).
        attachment_only: dict[int, attachment_hits.AttachmentMatch] = {}
        if walk == "text" and page_rows:
            attachment_only = attachment_hits.fetch_attachment_only_matches(
                conn, parsed, [int(row[0]) for row in page_rows])
        terms = parsed.semantic_text.split()
        my_addresses = _my_addresses(parsed)
        results: list[SearchResult] = []
        for rank, (mid, account_id, subject, from_addr, from_name,
                   date_sent, internal_date, has_attachments,
                   sender_key) in enumerate(page_rows, start=1):
            match = attachment_only.get(int(mid))
            results.append(SearchResult(
                message_id=mid, account_id=account_id,
                rank=rank, score=1.0 / rank, rrf_score=0.0,
                subject=subject, from_addr=from_addr, from_name=from_name,
                date_sent=date_sent, internal_date=internal_date,
                snippet=("" if match is None else
                         make_snippet(match.text, terms, snippet_width)),
                snippet_source="header" if match is None else "attachment",
                attachment_filename=None if match is None else match.filename,
                has_attachments=has_attachments,
                from_me=is_from_me(sender_key, my_addresses),
                matched_chunk_id=None if match is None else match.chunk_id,
                matched_chunk_table=("message" if match is None
                                     else "attachment_chunks"),
            ))
        next_keyset: KeysetCursor | None = None
        if has_more and page_rows:
            (last_id, _, _, _, _, last_date_sent, last_internal_date,
             *_) = page_rows[-1]
            next_keyset = KeysetCursor(
                ts=last_internal_date or last_date_sent,
                id=int(last_id),
                # Stamped from the walk that actually produced these rows,
                # never from a caller's argument re-derived a layer up.
                order=order,
                walk=walk,
            )
        return results, next_keyset

    def _retrieve_pool(
        self,
        conn: psycopg.Connection,
        parsed: ParsedQuery,
        candidates_per_arm: int,
        rerank_pool_size: int,
        *,
        exclude: frozenset[int] = frozenset(),
    ) -> list[FusedHit]:
        """Fuse the five arms and cut to ``rerank_pool_size``.

        ``exclude`` drops already-served messages *before* the cut, so a
        grown pool holds up to ``rerank_pool_size`` unseen rows rather than
        that many minus the ones it then throws away (#426).
        """
        # Lazy import to avoid circular dependency (arms imports ArmHit from this module)
        from localmail.search.arms import (
            arm_bm25_chunks, arm_bm25_messages, arm_vector_chunks,
            arm_vector_attachment_chunks,
        )
        from localmail.search.arm_attachment_text import (
            arm_bm25_attachment_chunks,
        )
        apply_retrieval_settings(conn)
        a1 = arm_bm25_messages(conn, parsed, self._cfg, limit=candidates_per_arm)
        a2 = arm_bm25_chunks(conn, parsed, self._cfg, limit=candidates_per_arm)
        # Never empty here: a query with no positive term (`-acme`) is not
        # rankable, so it takes the date walk instead (#419).
        qvec = self._embeddings.embed_query(parsed.rewritten_text or parsed.semantic_text)
        a3 = arm_vector_chunks(conn, parsed, self._cfg, qvec, limit=candidates_per_arm)
        a4 = arm_vector_attachment_chunks(conn, parsed, self._cfg, qvec, limit=candidates_per_arm)
        # The second lexical vote for attachment text; arm 1 casts the
        # first (#475).
        a5 = arm_bm25_attachment_chunks(conn, parsed, self._cfg, limit=candidates_per_arm)
        fused = rrf_fuse([a1, a2, a3, a4, a5], k=self._cfg.rrf_k)
        if exclude:
            fused = [h for h in fused if h.message_id not in exclude]
        return self._cut_pool(conn, fused, rerank_pool_size)

    def _cut_pool(
        self, conn: psycopg.Connection, fused: Sequence[FusedHit], limit: int,
    ) -> list[FusedHit]:
        """Take the top ``limit`` fused hits, breaking ties by date.

        The cut decides *which* equally relevant rows survive to be
        hydrated, so applying the date rule only in ``_build_results``
        would order the page exactly and still drop a newer message in
        favour of an equally relevant older one before that page existed.

        ``rrf_fuse`` cannot do this itself: it is pure, and a fused hit is
        a bare ``message_id``. Here there is a connection, so the dates are
        real rather than proxied through ``message_id`` — which looks like
        a recency proxy and is not one, being assigned at sync time (an
        archive import gives 2005 mail today's ids).

        One indexed lookup over at most ``5 * candidates_per_arm`` ids, and
        skipped entirely when the pool already fits.

        Takes a ``Sequence`` and returns a fresh list on **both** paths, so
        the caller's own list is never reordered as a side effect — with
        ``list`` in and ``.sort()`` here, the short-circuit handed back the
        argument untouched while the other branch mutated it, one signature
        with two aliasing contracts. The copy is at most 3200 pointers
        beside a database round trip.
        """
        if len(fused) <= limit:
            # Nothing is dropped, so the order the caller sees is decided
            # by `_build_results` on the same key. Saves the query on the
            # common small-pool path.
            return list(fused)
        dates = self._fetch_sort_dates(conn, [h.message_id for h in fused])
        ordered = sorted(
            fused,
            key=lambda h: relevance_key(score=h.rrf_score,
                                        when=dates[h.message_id],
                                        message_id=h.message_id),
            reverse=True,
        )
        return ordered[:limit]

    @staticmethod
    def _fetch_sort_dates(
        conn: psycopg.Connection, message_ids: list[int],
    ) -> dict[int, datetime | None]:
        """``date_keyset.DATE_EXPR_SQL`` per id, for the pool cut.

        Composed, never restated: that constant is the expression
        ``messages_recent_idx`` is built on and the date walk orders by, so
        the cut and the walk cannot disagree about which of two messages is
        newer. Keyed on the PK, a swapped argument order here would cost no
        plan — it would silently order the rank path by the sender-supplied
        ``Date:`` header while everything else used the delivery time. It
        is alias-qualified, hence ``FROM messages m``.

        The result is **total over ``message_ids``**: an id absent from
        ``messages`` maps to ``None`` (undated), which ``relevance_key``
        sorts last. Deciding that here rather than at the call site is what
        makes it one decision — the row was in the pool, so dropping it
        would be a silent second cut, and a ``KeyError`` would be a crash
        on a row the caller legitimately holds. Reachable when a message is
        deleted between the retrieval arms and this query: both run on one
        connection, but READ COMMITTED re-snapshots per statement.
        """
        if not message_ids:
            return {}
        dates: dict[int, datetime | None] = dict.fromkeys(message_ids)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT m.id, {DATE_EXPR_SQL} FROM messages m"
                " WHERE m.id = ANY(%s)",
                (message_ids,),
            )
            dates.update(cur.fetchall())
        return dates

    def _hydrate(
        self, conn: psycopg.Connection, fused: list[FusedHit], *,
        my_addresses: tuple[str, ...],
    ) -> list[dict]:
        """Pull message + chunk text for each fused hit, returned in fused order.

        ``my_addresses`` decides each row's ``from_me`` (#493). It has no
        default: an empty tuple marks nothing, so it must be written.

        A hit whose message no longer exists is dropped, so the result can be
        shorter than ``fused`` (#372).

        For message_chunks hits, also fetches the chunk text and kind so that
        the snippet reflects the exact matched chunk rather than the message body.
        For attachment_chunks hits, fetches chunk text and the sha256 (bytes) so
        that _build_results can later resolve attachment_filename from the carrying
        message's JSONB attachments column.
        """
        if not fused:
            return []
        msg_ids = [h.message_id for h in fused]
        msgs: dict[int, dict] = {}
        with conn.cursor() as cur:
            cur.execute(
                "SELECT m.id, m.account_id, m.subject, m.from_addr, m.from_name,"
                " m.date_sent, m.internal_date, m.body_text,"
                f" {HAS_ATTACHMENT_SQL}, {SENDER_KEY_SQL}"
                " FROM messages m WHERE m.id = ANY(%s)", (msg_ids,))
            for (mid, acct, subj, fa, fn, ds, intd, body, has_att,
                 sender_key) in cur.fetchall():
                msgs[mid] = {"account_id": acct, "subject": subj, "from_addr": fa,
                             "from_name": fn, "date_sent": ds, "internal_date": intd,
                             "body_text": body, "has_attachments": has_att,
                             "from_me": is_from_me(sender_key, my_addresses)}

            # Fetch message_chunks text+kind for Arms 2 and 3 hits.
            msg_chunk_ids = [
                h.best_chunk_id for h in fused
                if h.best_chunk_id and h.best_chunk_table == "message_chunks"
            ]
            msg_chunks: dict[int, tuple[str, str]] = {}
            if msg_chunk_ids:
                cur.execute(
                    "SELECT id, text, kind FROM message_chunks WHERE id = ANY(%s)",
                    (msg_chunk_ids,),
                )
                msg_chunks = {cid: (t, k) for cid, t, k in cur.fetchall()}

            # Fetch attachment_chunks text+sha256 for Arm 4 hits.
            att_chunk_ids = [
                h.best_chunk_id for h in fused
                if h.best_chunk_id and h.best_chunk_table == "attachment_chunks"
            ]
            att_chunks: dict[int, tuple[str, bytes]] = {}
            if att_chunk_ids:
                cur.execute(
                    "SELECT id, text, sha256 FROM attachment_chunks WHERE id = ANY(%s)",
                    (att_chunk_ids,),
                )
                att_chunks = {cid: (t, sha) for cid, t, sha in cur.fetchall()}

        out = []
        for h in fused:
            m = msgs.get(h.message_id)
            if m is None:
                # Deleted between the arms and this SELECT (READ COMMITTED);
                # dropped rather than served as a row of defaults (#372).
                log.debug("search hit dropped: message %s gone before hydration",
                          h.message_id)
                continue
            chunk_kind: str | None = None
            attachment_sha256_hex: str | None = None

            if h.best_chunk_table == "attachment_chunks" and h.best_chunk_id in att_chunks:
                snip_text, sha_bytes = att_chunks[h.best_chunk_id]
                attachment_sha256_hex = sha_bytes.hex()
            elif (h.best_chunk_table != "attachment_chunks"
                  and h.best_chunk_id and h.best_chunk_id in msg_chunks):
                snip_text, chunk_kind = msg_chunks[h.best_chunk_id]
            else:
                snip_text = m.get("body_text") or ""

            out.append({
                "fused": h,
                "msg": m,
                "snippet_source_text": snip_text or "",
                "chunk_kind": chunk_kind,
                "attachment_sha256_hex": attachment_sha256_hex,
            })
        return out

    def _snippet_width(self, snippet_chars: int | None) -> int:
        """Resolve a caller's snippet width; ``None`` is the configured default.

        Uncapped — the ceiling is an operator's bound for *network* callers,
        applied at the api boundary by passing ``max_chars``; a library
        caller asking for a 5,000-character window is not doing anything
        wrong. The type and floor rule itself is
        ``snippet_width.snippet_width_error``, shared with that boundary so
        an identical *type* mistake cannot earn two wordings (#390). The
        **floor** refusal still differs between the layers, deliberately: a
        capped caller is told the range, an uncapped one only the floor,
        since naming a ceiling an uncapped caller does not have would send
        them to a limit that does not apply. One rule, two audiences —
        ``test_the_uncapped_floor_refusal_does_not_invent_a_ceiling``
        requires the difference. Raised before any IO so a library caller's
        bug is loud and costs nothing.
        """
        if snippet_chars is None:
            return self._cfg.snippet_width_chars
        error = snippet_width_error(snippet_chars, max_chars=None)
        if error is not None:
            raise ValueError(error)
        return snippet_chars

    def _build_results(
        self,
        hydrated: list[dict],
        parsed: ParsedQuery,
        rerank_scores: list[float],
        page: int,
        page_size: int,
        conn: psycopg.Connection | None = None,
        sort: SortMode = DEFAULT_SORT,
        *,
        snippet_width: int,
    ) -> list[SearchResult]:
        """Assemble SearchResult objects for one page from the ordered hydrated pool.

        `conn` is required when any hydrated item has snippet_source='attachment' so
        that attachment_filename can be resolved via a JSONB lookup. It is optional
        (and unused) when no attachment hits are present, preserving backward
        compatibility with callers that hold no live connection at this point.

        `sort="rank"` (default) orders by rerank score — the relevance-first
        behavior.

        `sort="date"` would keep the same retrieval pool (so "what matches"
        is unchanged) and order the page by
        ``COALESCE(internal_date, date_sent) DESC NULLS LAST``. **That
        branch is unreachable** — every caller of this method resolves to
        ``sort="rank"``, because ``Searcher.search`` routes both
        ``sort="date"`` and every blank query to ``_date_keyset_search``
        before the hybrid pool is built. See ``_date_sort_key``, which is
        the key it sorts by, and
        ``tests/test_searcher_pool_sort_unreachable.py``, which pins it. Do
        **not** add ``sort_order`` handling to that branch "for symmetry":
        it would be tested against code that never runs.
        """
        terms = parsed.semantic_text.split()
        ordered = _ordered_pool(hydrated, rerank_scores, sort)
        start = (page - 1) * page_size
        end = start + page_size
        out: list[SearchResult] = []
        for i, (item, score) in enumerate(ordered[start:end], start=1):
            h = item["fused"]
            m = item["msg"]
            snip = make_snippet(
                item["snippet_source_text"], terms,
                width=snippet_width,
            )
            if h.best_chunk_table == "attachment_chunks":
                source: Literal["header", "body", "attachment"] = "attachment"
            elif item.get("chunk_kind") == "body":
                source = "body"
            else:
                source = "header"

            attachment_filename: str | None = None
            if source == "attachment":
                sha_hex = item.get("attachment_sha256_hex")
                if sha_hex and conn is not None:
                    # Resolve the original filename from the carrying message's
                    # JSONB attachments column. The N+1 lookup is bounded by
                    # page_size, so it's acceptable here.
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT elem ->> 'filename' "
                            "FROM messages, jsonb_array_elements(attachments) elem "
                            "WHERE messages.id = %s AND elem ->> 'sha256' = %s "
                            "LIMIT 1",
                            (h.message_id, sha_hex),
                        )
                        row = cur.fetchone()
                        if row and row[0]:
                            attachment_filename = row[0]

            out.append(SearchResult(
                message_id=h.message_id, account_id=m.get("account_id", 0),
                rank=i, score=float(score), rrf_score=h.rrf_score,
                subject=m.get("subject"), from_addr=m.get("from_addr"),
                from_name=m.get("from_name"), date_sent=m.get("date_sent"),
                internal_date=m.get("internal_date"),
                snippet=snip, snippet_source=source,
                attachment_filename=attachment_filename,
                # `m` is `{}` for a message deleted between retrieval and
                # hydration (as `account_id`'s default above), and a deleted
                # message has no attachments; dropping such hits is #372. A
                # present row is subscripted rather than `.get(…, False)`:
                # `_hydrate` always selects the key, and if it ever stops, a
                # `KeyError` beats a silent `False`.
                has_attachments=m["has_attachments"],
                from_me=m["from_me"],
                matched_chunk_id=h.best_chunk_id,
                matched_chunk_table=h.best_chunk_table,
            ))
        return out

    def continue_page(
        self, search_token: str, page: int, *, user_id: int | None = None,
        snippet_chars: int | None = None,
    ) -> SearchPage:
        """Serve subsequent pages from the cached pool. Raises if past pool's end.

        ``user_id`` namespaces cached pools so a cursor minted by user A cannot
        be replayed by user B. If the cached pool's ``user_id`` does not
        match, the cache lookup is treated as a miss — the caller can fall
        back to a fresh search rather than reusing another user's pool.

        ``snippet_chars`` sizes this page's snippet window (``None`` = the
        configured default); it takes its own width, independent of page 1's.

        Zero DB round-trips when the page slice contains no attachment hits.
        Opens a short-lived connection only when filename resolution is needed
        (i.e. at least one hit in the hydrated pool has best_chunk_table ==
        'attachment_chunks').
        """
        width = self._snippet_width(snippet_chars)
        import math
        entry = self._cache.get(search_token)  # may raise CacheMissError
        if user_id is not None and entry.user_id != user_id:
            raise CacheMissError(search_token)
        page_size = entry.page_size
        hydrated = entry.hydrated
        pool_size = len(hydrated)
        # A grown pool starts at the page that triggered the grow, with every
        # row served before it removed (#426). Ungrown pools start at 1.
        first_page = entry.first_page
        if 1 <= page < first_page:
            # Pages served before a grow are not in the grown pool; the
            # caller re-runs the search, as for any expired cursor.
            raise CacheMissError(search_token)
        local_page = page - first_page + 1
        max_page = max(1, math.ceil(pool_size / page_size))
        if page < 1 or local_page > max_page:
            raise PageOutOfPoolError(
                f"page {page} out of pool (pool_size={pool_size}, page_size={page_size}); "
                "call grow_pool to widen the candidate pool"
            )
        needs_filename = any(
            item["fused"].best_chunk_table == "attachment_chunks" for item in hydrated
        )
        sort: SortMode = entry.sort
        if needs_filename:
            with self._pool.connection() as conn:
                results = self._build_results(
                    hydrated, entry.parsed, entry.scores, local_page,
                    page_size, conn=conn, sort=sort, snippet_width=width,
                )
        else:
            results = self._build_results(
                hydrated, entry.parsed, entry.scores, local_page,
                page_size, conn=None, sort=sort, snippet_width=width,
            )
        return SearchPage(
            results=results, page=page, page_size=page_size, pool_size=pool_size,
            candidates_per_arm=entry.candidates_per_arm,
            has_more_in_pool=pool_size > local_page * page_size,
            can_grow_pool=True,
            search_token=search_token, query=entry.parsed,
            timing_ms={"cache_hit": 0.0},
            sort_applied=sort,
            rankable=is_rankable(free_text=entry.parsed.free_text),
        )

    def grow_pool(
        self, search_token: str, candidates_per_arm: int, *, page: int,
        user_id: int | None = None, snippet_chars: int | None = None,
    ) -> SearchPage:
        """Re-run the pipeline with a larger candidate pool; return ``page``.

        Every row the pages before ``page`` already served is left out of the
        grown pool, and the pool stays under ``search_token``, so a caller
        paging on past a grow sees each message once (#426). It used to
        return the grown pool's page 1 under a new token, which re-ranked to
        mostly the same top hits: page 3 of a search repeated page 1.

        ``page`` is the page the caller asked for, keyword-only with no
        default: a forgotten one would serve page 1 again, which is #426. A
        page below the pool's ``first_page`` (served before an earlier grow)
        is a ``CacheMissError``, like any expired cursor.

        ``user_id`` enforces the same cache-scoping invariant as
        :meth:`continue_page`: a cursor minted by user A is treated as
        unknown when presented under user B's identity.

        ``snippet_chars`` sizes the returned page's snippet window (``None``
        = the configured default); it takes its own width, independent of
        whatever width the prior page used.
        """
        width = self._snippet_width(snippet_chars)
        entry = self._cache.get(search_token)
        if user_id is not None and entry.user_id != user_id:
            raise CacheMissError(search_token)
        first_page = entry.first_page
        if page < first_page:
            raise CacheMissError(search_token)
        page_size = entry.page_size
        served = _ordered_pool(entry.hydrated, entry.scores, entry.sort)
        excluded: frozenset[int] = entry.excluded_ids | {
            item["fused"].message_id
            for item, _ in served[:(page - first_page) * page_size]
        }
        parsed = entry.parsed
        # rerank pool grows proportionally so the larger arm output isn't wasted
        rps = max(candidates_per_arm, entry.rerank_pool_size)
        with self._pool.connection() as conn:
            parsed = self._resolve_account_names(conn, parsed)
            fused = self._retrieve_pool(conn, parsed, candidates_per_arm, rps,
                                        exclude=excluded)
            hydrated = self._hydrate(
                conn, fused, my_addresses=_my_addresses(parsed))
        # Connection released. Reranker runs without holding a pool connection.
        if self._reranker and hydrated:
            cap = self._cfg.rerank_max_chars
            snippets = [item["snippet_source_text"][:cap] for item in hydrated]
            scores = _safe_rerank(
                self._reranker,
                parsed.rewritten_text or parsed.semantic_text,
                snippets,
                fallback=[item["fused"].rrf_score for item in hydrated],
            )
        else:
            scores = [item["fused"].rrf_score for item in hydrated]
        # `replace` carries `sort`, `sort_order` and `user_id` over from the
        # entry: `PoolMetadata` reads the first two back to decide whether a
        # paging request contradicts the pool (#312).
        self._cache.put(search_token, replace(
            entry,
            parsed=parsed, hydrated=hydrated, scores=scores,
            candidates_per_arm=candidates_per_arm, rerank_pool_size=rps,
            first_page=page, excluded_ids=excluded,
        ))
        return self.continue_page(search_token, page, user_id=user_id,
                                  snippet_chars=width)

    def search(
        self,
        query: str,
        *,
        allowed_account_ids: list[int] | None,
        page_size: int | None = None,
        candidates_per_arm: int | None = None,
        rerank_pool_size: int | None = None,
        use_cache: bool = True,
        smart: bool = False,
        disable_rerank: bool = False,
        user_id: int | None = None,
        sort: SortMode | None = None,
        sort_order: SortOrder | None = None,
        keyset_cursor: KeysetCursor | None = None,
        snippet_chars: int | None = None,
    ) -> SearchPage:
        """Run the full search pipeline and return page 1.

        `allowed_account_ids` is **required and has no default** — pass `None`
        to mean "no ACL" (CLI and other local callers keep full DSL power), or
        the caller's granted account ids. It is deliberately not defaulted: a
        forgotten kwarg would silently widen a scoped caller to the whole
        archive rather than raising.

        `disable_rerank=True` short-circuits the cross-encoder and ranks by
        RRF score only. Useful for low-latency or debugging paths.

        `sort="date"` takes the date-ordered keyset walk directly
        (`_date_keyset_search`) rather than the hybrid retrieval pool —
        true whether or not there is free text. A query with **no** free
        text resolves to `"date"` too, whatever was stated, so it takes
        that same walk; stating `"rank"` for one is refused rather than
        silently dropped (#324, see below). The pool is reached only by the
        remaining branch: a resolved `sort="rank"`, which requires non-blank
        free text. ``continue_page`` honors whichever `(sort, sort_order)`
        pair was in force when the cursor was minted.

        `sort=None` means "unstated" — the spelling every other layer of this
        cluster uses since #308 — and is resolved here, once, before anything
        reads it. It used to be neither accepted nor rejected: it fell through
        the `== "date"` test to the same ordering by accident, and was then
        cached as the pool's own sort, which `_check_pool_sort` reads back to
        decide a 400 (#312).

        Since #324 that resolution reads the **query** as well as the
        default (`sort_axes.resolve_sort`), which is why it happens after
        `parse_query` rather than at the top: a query with no free text —
        blank, or only filter operators, since the operators are lifted out
        by then — has nothing for the hybrid pool to rank against, so the
        date walk is the only branch that can serve it. An unstated `sort`
        therefore resolves to `TEXTLESS_SORT` for such a query, and a
        **stated** `sort="rank"` raises `SortNotApplicable` rather than
        being dropped in silence the way it used to be.

        `sort_order` is orthogonal to `sort` and resolves once, here, into
        `effective_order` — every read below goes through that local, never
        the raw parameter. **With a `keyset_cursor` in hand the cursor's own
        direction is what an unstated `sort_order` resolves to**, not
        `DEFAULT_SORT_ORDER`: the cursor is a statement about ordering that
        we minted, so paging the documented way (state the order once, then
        send only the cursor back) continues the walk instead of silently
        reversing it. A *stated* `sort_order` that contradicts the cursor
        raises `KeysetOrderMismatch` rather than either side winning
        quietly. Only the direction is inherited — `sort` is not, because
        `KeysetCursorUnusable` below is the guard for a keyset cursor
        reaching the hybrid branch, and inferring the sort would retire it.
        With no cursor, an unstated `sort_order` is `DEFAULT_SORT_ORDER`
        ("desc"). `sort_order="asc"` only takes effect on the
        date-ordered keyset branch (`_date_keyset_search`, reached by
        `sort="date"` — with or without free text — or by any blank query),
        where both the ORDER BY and the keyset predicate flip to walk the
        archive oldest-first. Pairing it with a **resolved** `sort="rank"`
        raises `SortOrderNotApplicable` — the rank path serves a bounded
        candidate pool, so reversing it would surface the least relevant of
        the top hits rather than the oldest of the archive. It reads the
        resolved sort, so it reasons about the branch that will actually
        serve the request: `sort_order="asc"` on a textless query is
        **honoured** (that query resolves to `TEXTLESS_SORT`), where it used
        to be refused for naming a rank path such a request never takes
        (#324). Checked before any IO, though after the parse the resolution
        now needs.

        `snippet_chars` sizes the snippet window for this page (``None`` =
        `snippet_width_chars`). On the date walk only a hit that matched
        through an attachment alone has a snippet to size (#475).
        """
        t0 = time.monotonic()
        # `sort` is *not* resolved here. Its resolution reads the query
        # (#324) — a query with no free text can only be served by the date
        # walk — and the query is not parsed yet, so `effective_sort` is
        # computed below, right after `parse_query`. Resolving it early from
        # `DEFAULT_SORT` alone is what made the rank+asc guard reason about
        # a branch the request would never take.
        #
        # A cursor is a statement about ordering, and it is one we minted, so
        # it outranks an *unstated* argument — the rule `resolve_cursor_plan`
        # applies on the wire, applied here so library callers get it too.
        # Only the direction is inherited: `sort` is not, because a keyset
        # cursor reaching the hybrid branch is already refused below by
        # `KeysetCursorUnusable`, and inferring it here would silently retire
        # that guard.
        # Both axes are membership-checked here, once, before either is read
        # and ahead of every guard below — including the cursor's, which is
        # why this sits above the block that reads `keyset_cursor.order`.
        #
        # `date_keyset` already reasons that CI runs no mypy step, so a wrong
        # literal from a library caller has to be caught at runtime — but its
        # checks are only reachable on the date branch, so the rank branch
        # validated neither axis, and `sort` was never validated at all.
        # Both silences were live: `sort="Date"` fell through the `== "date"`
        # test below into the hybrid branch, serving rank ordering *and*
        # `next_keyset=None` so the walk ended after one page; and
        # `sort_order="ASC"` missed the exact-match refusal just below, so
        # the rank path neither honoured, validated, nor reported it.
        #
        # Both axes are checked as *stated* (#348). For `sort` that is the
        # #324 rule: a textless query resolves to `TEXTLESS_SORT` whatever
        # arrived, so a misspelling would be swallowed on exactly the branch
        # that used to swallow it. For `sort_order` it is what lets this
        # precede the cursor block. An unstated axis is likewise not a
        # claim that can be wrong, so the `is not None` guards cost no
        # coverage.
        #
        # Reading the stated value leaves one substitution unseen — a
        # `keyset_cursor`'s own `order`, which is neither the caller's value
        # nor a module constant — so the cursor block below asks the same
        # rule a second time for it. An earlier wording here claimed that
        # substitution "cannot be wrong" because the direction is *decoded*;
        # that holds for `decode_keyset_cursor` and not for `KeysetCursor`,
        # which any library caller may construct by hand.
        #
        # Above `KeysetOrderMismatch` because a value that is not a value
        # cannot meaningfully contradict a cursor: that guard would report a
        # typo as a paging disagreement, in wording that is a coincidence of
        # which cursor was in hand ("pass sort_order='asc'" against an
        # ascending one, "'desc'" against a descending one). `run_search`
        # orders the two the same way, so the layers cannot answer one input
        # differently — the #344 lesson.
        #
        # A plain `ValueError`, not a `SearchArgumentRefused`: a membership
        # error is a *type* error a well-typed caller cannot make, where
        # every member of that family is a *cross-argument* error a
        # well-typed caller makes routinely. And since #348 `run_search`
        # refuses these at the boundary, membership would be inert at both
        # catch sites — the catch could never see one. The rule is the pure
        # `sort_axes.sort_membership_error`, shared with that boundary so one
        # rule cannot be worded two ways.
        membership_error = sort_membership_error(sort=sort,
                                                 sort_order=sort_order)
        if membership_error is not None:
            raise ValueError(membership_error)
        # After membership, ahead of everything else (#348's ordering) — the
        # cursor block, the rewriter, `parse_query`, any IO. A malformed
        # `snippet_chars` from a library caller is a type error like the
        # membership one above, not a cross-argument refusal, so it belongs
        # beside it rather than after the guards that reason about the query.
        snippet_width = self._snippet_width(snippet_chars)
        if keyset_cursor is not None:
            # The cursor's direction is the resolution's **third** source,
            # and the stated reading above cannot see it (#348 review). With
            # `sort_order` unstated this is what `effective_order` becomes,
            # so without this reading nothing validates it: `date_keyset`
            # still refuses it in the same words, but only after a connection
            # is opened and, on the smart path, after a full rewrite round
            # trip — the "wording *and the cost*" property
            # `test_an_unknown_sort_order_is_refused_on_the_date_path` is
            # named for, and the pre-IO contract this family rests on.
            #
            # `KeysetCursor` is a plain frozen dataclass, so a *decoded*
            # direction is a property of `decode_keyset_cursor`, not of the
            # type. HTTP and MCP always decode; the library and CLI callers
            # these runtime checks exist for construct one directly.
            #
            # Ahead of the mismatch guard for the reason the stated reading
            # is ahead of everything: a direction that is not a direction
            # cannot be contradicted. Against `sort_order='asc'` that guard
            # fired first and answered "pass sort_order='ASC'" — quoting the
            # invalid value back as the remedy.
            cursor_error = sort_membership_error(
                sort=None, sort_order=keyset_cursor.order)
            if cursor_error is not None:
                raise ValueError(f"keyset_cursor: {cursor_error}")
            if sort_order is not None and sort_order != keyset_cursor.order:
                raise KeysetOrderMismatch(
                    f"sort_order={sort_order!r} contradicts the cursor, which "
                    f"continues a {keyset_cursor.order}ending walk; pass "
                    f"sort_order={keyset_cursor.order!r} or omit it"
                )
            effective_order: SortOrder = keyset_cursor.order
        else:
            effective_order = (
                DEFAULT_SORT_ORDER if sort_order is None else sort_order
            )
        cfg = self._cfg
        effective_page_size: int = min(page_size or cfg.page_size_default,
                                       cfg.page_size_max)
        cpa = candidates_per_arm or cfg.candidates_per_arm
        rps = rerank_pool_size or cfg.rerank_pool_size
        if smart and self._rewriter is None:
            raise RuntimeError("--smart requires a configured rewriter (Phase 4)")

        timing: dict[str, float] = {}
        t = time.monotonic()
        parsed = parse_query(query)
        timing["parse"] = (time.monotonic() - t) * 1000

        # A text-walk cursor needs its query back (#326). The walk that
        # minted it rebuilds its FTS predicate from the re-sent query; with
        # none, the branch below would answer from the archive walk and
        # hand back the next page of everything, presented as a
        # continuation of the search. Judged on ``parsed.free_text`` rather
        # than the caller's raw argument, which is where #308's follow-up
        # defect lived: ``subject:invoice`` is a non-empty request field
        # that parses down to nothing. Before any connection is opened, so
        # a caller error costs no IO. An archive-walk cursor is accepted
        # with any query — refusing it would forbid the blank-query paging
        # #322 added.
        #
        # It runs **ahead of the two sort guards** (#344). Both rules are
        # true of `search("", keyset_cursor=<text-walk>, sort="rank")`, so
        # this is about which diagnosis the caller is shown — and the api
        # boundary has always shown the cursor one, `resolve_cursor_plan`
        # never consulting the textless rule once a cursor is present.
        # Ordered the other way here, one shape was answered differently
        # over HTTP than from a library call: the
        # two-layers-wording-one-rule-differently defect this cluster keeps
        # filing.
        #
        # The two remedies read alike and do not end alike, which is the
        # better reason to prefer this one: acting on the textless message
        # (drop `sort`, or pass `sort="date"`) leaves the cursor's real
        # problem in place, while acting on this one — re-send the query —
        # makes `free_text` non-blank, so `resolve_sort` returns `rank`, the
        # hybrid branch is taken, and the caller meets `KeysetCursorUnusable`
        # a second time from the guard below. Two round trips either way for
        # that shape; the cursor diagnosis is at least the root cause.
        #
        # Reading `parsed.free_text` before the smart rewrite and the ACL
        # clamp is safe for the reason spelled out below — neither touches
        # it. It saves no *extra* IO, though, and an earlier draft of this
        # comment claimed it did: the rewriter runs only under
        # `parsed.free_text.strip()`, and this guard fires only when that
        # string is blank, so no rewrite was ever paid for on this path.
        if keyset_cursor is not None:
            walk_error = keyset_walk_error(cursor_walk=keyset_cursor.walk,
                                           free_text=parsed.free_text)
            if walk_error is not None:
                raise KeysetCursorUnusable(walk_error)

        # `sort` resolves *here* because it reads the query (#324). A query
        # with no free text has nothing for the hybrid pool to rank against,
        # so the date walk is the only branch that can serve it — which it
        # always did, silently, whatever `sort` said. #322 gave that walk a
        # cursor recording `date`, turning the silent drop into a
        # contradiction the caller met one page later: accepted on page 1,
        # refused on page 2.
        #
        # Reading `parsed.free_text` before the smart rewrite and the ACL
        # clamp is safe and deliberate: `apply_rewrite` leaves `free_text`
        # untouched (it adds `rewritten_text`/`expansion_terms` so lexical
        # exact-recall survives) and `_clamp_account_ids_to_acl` touches
        # only `filters`. So this is the same string the branch below sees.
        #
        # The refusal is judged from the same pure rule the api boundary
        # asks (`sort_axes`), so the two cannot word it differently — the
        # `keyset_walk_error` arrangement. Before any IO, so a caller error
        # costs no connection.
        sort_error = sort_applicability_error(requested=sort,
                                              free_text=parsed.free_text)
        if sort_error is not None:
            raise SortNotApplicable(sort_error)
        effective_sort: SortMode = resolve_sort(requested=sort,
                                                free_text=parsed.free_text)
        # Read once, from the same string `effective_sort` was resolved
        # from, and stamped on whichever branch below answers. Reporting it
        # is what lets a client stop inferring rankability from the
        # ordering — `sort_applied` is `date` both for a query with nothing
        # to rank and for a text query whose caller asked for date (#353).
        rankable = is_rankable(free_text=parsed.free_text)
        # Refused rather than honoured: the rank path serves a bounded
        # candidate pool, so reversing it returns the least relevant of the
        # top hits rather than of the archive — an artifact of where the
        # pool stopped, wearing the shape of an answer. Refused rather than
        # ignored because a stated parameter the server will not honour is
        # reported, never dropped (#308, #312).
        #
        # It reads the *resolved* sort, which is what makes it reason about
        # the branch that will actually serve the request: `sort_order='asc'`
        # on a textless query used to be refused naming `sort='rank'`, a path
        # such a request has never taken. That was #324's inverse face, and
        # the two had to be fixed together — whatever page 1 decides a stated
        # sort means for a textless query, this guard reasons from the same
        # thing.
        order_error = sort_order_applicability_error(
            sort=effective_sort, sort_order=effective_order,
            continuing_pool=False)
        if order_error is not None:
            raise SortOrderNotApplicable(order_error)

        # The date branch below is the only reader of ``keyset_cursor``
        # (#308), so a cursor surviving to here selected the hybrid pool,
        # whose page 1 would go back as if it continued the walk — a restart
        # wearing a continuation's clothes. Raise rather than answer the
        # wrong question quietly. A named error, not an assert: asserts
        # vanish under ``python -O``.
        #
        # The blank-query shape used to land here too. It no longer does:
        # that branch honours the cursor now, so rejecting it would forbid
        # exactly the paging that reachability change adds.
        #
        # **Decided here rather than beside the branch it guards (#349).**
        # It used to sit immediately above `self._pool.connection()`, which
        # is pre-*pool* and post-*rewrite* — so on the smart path a caller
        # paid a full LLM round trip before being told their cursor was
        # unusable, and the family's "raised before any IO" contract was
        # already false where it is load-bearing. #349 reports that property
        # as verified; it was verified against `pool.connection` alone, and
        # the rewriter is a second IO route.
        #
        # The hoist is equivalent **in condition**, and deliberately earlier
        # in effect: reaching the old site meant `effective_sort != "date"`
        # (the date branch returns) and `effective_sort` is never reassigned
        # after it is resolved, so the condition is fully determined here.
        # What does change is what wins a race with it — an *uncaught*
        # rewriter failure (anything outside the three types the rewrite
        # block catches) used to surface instead of this refusal, and now
        # does not. That is the intended direction, and "exactly equivalent",
        # as this comment first read, claimed more than the reason below
        # supports. Unlike the walk guard above —
        # whose identical-looking claim was refuted, since it fires only on
        # blank text and the rewriter is gated on non-blank — this one *does*
        # save the round trip, because it fires on a non-empty query.
        if effective_sort != "date" and keyset_cursor is not None:
            raise KeysetCursorUnusable(
                "keyset_cursor is not readable by the hybrid pool branch; it "
                f"requires sort='date' or a blank query, got "
                f"sort={effective_sort!r} with a non-empty query"
            )

        rewrite_status: RewriteStatus = NOT_REQUESTED
        rewrite_note: str | None = None
        rewrite_note_code: RewriteNoteCode | None = None
        if smart and parsed.free_text.strip():
            t = time.monotonic()
            try:
                assert self._rewriter is not None
                result = self._rewriter.rewrite(parsed.free_text)
                parsed = apply_rewrite(
                    parsed, result,
                    max_expansion_terms=cfg.rewriter_max_expansion_terms,
                )
                rewrite_status = APPLIED
            except (httpx.HTTPError, httpx.InvalidURL, RewriteParseError) as exc:
                rewrite_status = FAILED
                rewrite_note_code = classify_rewrite_failure(exc)
                rewrite_note = note_for_code(
                    rewrite_note_code, model=cfg.rewriter_model
                )
                log.warning("smart rewrite skipped: %s", exc)
            timing["rewrite"] = (time.monotonic() - t) * 1000

        # Hard ACL clamp: no `account_id:` DSL token (from the injected ACL
        # scope OR smuggled through free text) may widen the account set past
        # the caller's grant. Applied after any smart rewrite and before every
        # retrieval branch, so the cached pool inherits the clamped filter and
        # continuation pages stay scoped too. None (CLI / local callers) is a
        # no-op inside the helper, so this call is unconditional.
        parsed = _clamp_account_ids_to_acl(parsed, allowed_account_ids)

        # The date-ordered keyset walk serves two intents that are one query.
        #
        # sort=date with free text: the hybrid path caps at
        # ``rerank_pool_size`` candidates fused by RRF, so a user searching
        # "e-ticket" sees only the top-K even though they asked for
        # chronological order. ``messages.fts_v2`` gives identical lexical
        # recall and the keyset cursor scrolls back arbitrarily far.
        #
        # A query with no free text, which resolves here whatever the sort
        # said: the hybrid pipeline degenerates for it (the BM25 arms
        # early-return with no terms, the vector arms rank by distance to
        # the embedding of the empty string), so such a query has always
        # been answered as a date-ordered list. It now paginates too —
        # before, it returned one page and no cursor, which is the branch
        # "show me my oldest mail" lands on — and a stated `sort="rank"` for
        # it is refused above rather than dropped here (#324).
        # One predicate, not two: `effective_sort` was resolved from this
        # same `parsed.free_text` above, so the `or walk_for_text(...)` arm
        # this used to carry is already inside it. Keeping both would be two
        # readings of one rule, which is the shape of the #308 follow-up
        # defect.
        if effective_sort == "date":
            t = time.monotonic()
            with self._pool.connection() as conn:
                parsed = self._resolve_account_names(conn, parsed)
                parsed = self._resolve_my_addresses(
                    conn, parsed, allowed_account_ids)
                self._maybe_warn_unpopulated_body_lang(conn, parsed)
                results, next_keyset = self._date_keyset_search(
                    conn, parsed, effective_page_size, keyset_cursor,
                    effective_order, snippet_width=snippet_width,
                )
            timing["retrieve"] = (time.monotonic() - t) * 1000
            timing["rerank"] = 0.0
            timing["total"] = (time.monotonic() - t0) * 1000
            return SearchPage(
                results=results, page=1, page_size=effective_page_size,
                pool_size=len(results), candidates_per_arm=cpa,
                has_more_in_pool=next_keyset is not None,
                can_grow_pool=False,
                search_token=None, query=parsed, timing_ms=timing,
                sort_applied=effective_sort,
                rankable=rankable,
                next_keyset=next_keyset,
                rewrite_status=rewrite_status,
                rewrite_note=rewrite_note,
                rewrite_note_code=rewrite_note_code,
            )

        with self._pool.connection() as conn:
            parsed = self._resolve_account_names(conn, parsed)
            parsed = self._resolve_my_addresses(
                conn, parsed, allowed_account_ids)
            self._maybe_warn_unpopulated_body_lang(conn, parsed)
            t = time.monotonic()
            fused = self._retrieve_pool(conn, parsed, cpa, rps)
            timing["retrieve"] = (time.monotonic() - t) * 1000
            hydrated = self._hydrate(
                conn, fused, my_addresses=_my_addresses(parsed))
        # Connection released. Reranker runs without holding a pool connection.
        t = time.monotonic()
        reranker = None if disable_rerank else self._reranker
        if reranker is not None and hydrated:
            snippets_for_rerank = [
                item["snippet_source_text"][: cfg.rerank_max_chars]
                for item in hydrated
            ]
            scores = _safe_rerank(
                reranker,
                parsed.rewritten_text or parsed.semantic_text,
                snippets_for_rerank,
                fallback=[item["fused"].rrf_score for item in hydrated],
            )
        else:
            scores = [item["fused"].rrf_score for item in hydrated]
        timing["rerank"] = (time.monotonic() - t) * 1000

        needs_filename = any(
            item["fused"].best_chunk_table == "attachment_chunks" for item in hydrated
        )
        if needs_filename:
            with self._pool.connection() as conn:
                results = self._build_results(hydrated, parsed, scores, page=1,
                                              page_size=effective_page_size, conn=conn,
                                              sort=effective_sort,
                                              snippet_width=snippet_width)
        else:
            results = self._build_results(hydrated, parsed, scores, page=1,
                                          page_size=effective_page_size, conn=None,
                                          sort=effective_sort,
                                          snippet_width=snippet_width)
        timing["total"] = (time.monotonic() - t0) * 1000

        token: str | None = None
        if use_cache:
            token = uuid.uuid4().hex[:16]
            self._cache.put(token, PoolEntry(
                parsed=parsed, hydrated=hydrated, scores=scores,
                candidates_per_arm=cpa, rerank_pool_size=rps,
                page_size=effective_page_size,
                user_id=user_id,
                sort=effective_sort,
                sort_order=effective_order,
                # A fresh pool; grow_pool rewrites both (#426).
                first_page=1, excluded_ids=frozenset(),
            ))
        pool_size = len(hydrated)
        return SearchPage(
            results=results, page=1, page_size=effective_page_size,
            pool_size=pool_size,
            candidates_per_arm=cpa,
            has_more_in_pool=pool_size > effective_page_size,
            can_grow_pool=True,
            search_token=token, query=parsed, timing_ms=timing,
            sort_applied=effective_sort,
            rankable=rankable,
            rewrite_status=rewrite_status,
            rewrite_note=rewrite_note,
            rewrite_note_code=rewrite_note_code,
        )
