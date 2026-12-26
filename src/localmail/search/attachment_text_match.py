# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Which documents a keyword query matches, from attachment text (#475).

An attachment's extracted text could be found by meaning and not by
keyword: ``attachment_chunks`` had an embedding and no ``tsvector``. Since
migration 0040 every chunk carries one (``fts``, GIN-indexed). This module
is the one rule for turning per-chunk matches into "this document matches",
and every consumer composes it (the date walk, the ``-word`` exclusion, arm
1, the walk's snippet lookup), so they cannot disagree about what a match
is. Pure: it composes SQL and parameters and runs nothing.

**Chunks are the stored unit, combined per document at query time.** A
tsvector over a whole document cannot exceed 1 MiB, so storing one would
need a size cap; a chunk's is a few KB. The query asks which chunks hold
each required term and keeps the documents where every required term was
found in *some* chunk (and no excluded term in any). For that it needs the
query's structure, which ``query.term_groups`` supplies: Postgres parses
each term, this module supplies only the AND / OR / NOT between them.

**Per document, not per message.** Words split between two attachments of
one mail, or between an attachment and the body, do not match; the same
rule file names follow (``attachment_names``).

**The messages predicate is ``m.id = ANY(ARRAY(SELECT …))``**, never
``EXISTS`` or ``IN``. Measured on a 40k-message archive, only that form is
fast for both a rare and a common word (0.2 ms and 33 ms a date-sorted
page): the array is computed once, ahead of the outer scan, so the planner
can still take the primary key for a rare word and the date index for a
common one. Every other form makes the attachment test a per-row filter
and walks the archive for a rare or absent word (about 290 ms there).

Two known imprecisions. An OR-ed alternative with no required term
(``a OR -b``) is skipped, since an empty document satisfies it and it would
match every document lacking a word (``names_match_sql`` turns the names
half off for the same reason). And ``term_groups`` reads an ``or`` glued to
what follows (``or"b"``) as a word where Postgres reads an operator.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from localmail.search.query import ParsedQuery, term_groups

#: A composed fragment or statement with its parameters, in text order.
Sql = tuple[str, list[Any]]

#: A term the user typed: Postgres parses it, so a ``"phrase"`` stays a
#: phrase and ``QX7-KLM`` the compound it is in ``messages.fts_v2``.
_TYPED_TERM_SQL = "websearch_to_tsquery('simple', %s)"
#: A ``--smart`` synonym: plain words, whatever it contains, exactly as
#: ``arms.build_lexical_tsquery`` reads it for arms 1 and 2.
_SYNONYM_SQL = "plainto_tsquery('simple', %s)"


@dataclass(frozen=True)
class _Term:
    text: str
    tsquery_sql: str

    def match(self) -> Sql:
        """``c.fts @@ <this term>``."""
        return f"c.fts @@ {self.tsquery_sql}", [self.text]


@dataclass(frozen=True)
class _Group:
    """One alternative: every required term, and no excluded one."""
    required: tuple[_Term, ...]
    excluded: tuple[_Term, ...]


def _groups(parsed: ParsedQuery) -> list[_Group]:
    """The alternatives that can match a document: the free text's groups
    that require something, then one single-term group per synonym."""
    groups = [
        _Group(tuple(_Term(t, _TYPED_TERM_SQL) for t in g.required),
               tuple(_Term(t, _TYPED_TERM_SQL) for t in g.excluded))
        for g in term_groups(parsed.free_text) if g.required
    ]
    groups.extend(
        _Group((_Term(term, _SYNONYM_SQL),), ())
        for term in parsed.expansion_terms
    )
    return groups


def _any_of(terms: Sequence[_Term]) -> Sql:
    """One tsquery matching a chunk that holds any of ``terms``."""
    sql = " || ".join(t.tsquery_sql for t in terms)
    return f"({sql})", [t.text for t in terms]


def _group_having(group: _Group) -> Sql:
    """The ``HAVING`` condition for one alternative, over a document's
    chunks.

    A term whose tsquery is empty (``²``, ``½``: a "word" to Python with no
    lexeme to Postgres) is ignored, as Postgres ignores it inside a whole
    query; hence ``numnode(…) = 0 OR``. That alone would let a group of
    nothing but such terms match every document in the scan, so the group
    also needs a chunk holding at least one of its required terms.
    """
    any_sql, params = _any_of(group.required)
    parts = [f"bool_or(c.fts @@ {any_sql})"]
    if len(group.required) > 1:
        for term in group.required:
            parts.append(f"(numnode({term.tsquery_sql}) = 0"
                         f" OR bool_or(c.fts @@ {term.tsquery_sql}))")
            params.extend([term.text, term.text])
    for term in group.excluded:
        parts.append(f"NOT bool_or(c.fts @@ {term.tsquery_sql})")
        params.append(term.text)
    return "(" + " AND ".join(parts) + ")", params


def _documents_sql(
    groups: Sequence[_Group], *, select: Sql, among: Sequence[bytes] | None,
) -> Sql:
    """``SELECT <select> FROM attachment_chunks c …`` for the documents
    ``groups`` match. The scan reads only chunks holding some term of some
    group (the excluded ones too: ``NOT bool_or`` must see them)."""
    every_term = [t for g in groups for t in (*g.required, *g.excluded)]
    scan_sql, scan_params = _any_of(every_term)
    having = [_group_having(g) for g in groups]
    among_sql = "" if among is None else " AND c.sha256 = ANY(%s)"
    sql = (
        f"SELECT {select[0]} FROM attachment_chunks c"
        f" WHERE c.fts @@ {scan_sql}{among_sql}"
        " GROUP BY c.sha256"
        " HAVING " + " OR ".join(h[0] for h in having)
    )
    params = [*select[1], *scan_params]
    if among is not None:
        params.append(list(among))
    for _, having_params in having:
        params.extend(having_params)
    return sql, params


def carries_document_sql(message_alias: str, sha256_expr: str) -> str:
    """``<message_alias>`` carries the document whose hash is
    ``sha256_expr`` (a ``bytea``). JSONB containment on
    ``messages.attachments``, which ``messages_attachments_gin`` serves; a
    document attached to several messages matches each of them. Shared by
    the vector attachment arm and everything here."""
    return (f"{message_alias}.attachments @> jsonb_build_array("
            f"jsonb_build_object('sha256', encode({sha256_expr}, 'hex')))")


def matching_documents_sql(parsed: ParsedQuery) -> Sql | None:
    """``SELECT c.sha256 …``: the documents ``parsed`` matches by keyword.

    ``None`` when the query has nothing a document could be required to
    hold (blank, punctuation, or only ``-word`` terms): composing a
    statement for it would match every document, or none, by accident.
    """
    groups = _groups(parsed)
    if not groups:
        return None
    return _documents_sql(groups, select=("c.sha256", []), among=None)


def ranked_documents_sql(
    parsed: ParsedQuery, *, weight: float, among: Sequence[bytes] | None,
) -> Sql | None:
    """The matching documents with a score and their best chunk:
    ``SELECT c.sha256, score, chunk_id …``.

    ``score`` is the best chunk's ``ts_rank_cd`` against the OR of every
    required term, with every label weighted ``weight`` (chunk lexemes are
    unlabelled, so this is how a caller puts them on the body's scale).
    ``chunk_id`` is that chunk, ties to the lowest id; it holds a required
    term, so it is the one to show.

    ``among`` restricts the match to those documents (``None``: all of
    them). Keyword-only with no default, so "every document" is written at
    the call site, not arrived at by leaving an argument out.
    """
    groups = _groups(parsed)
    if not groups:
        return None
    rank_sql, rank_params = _any_of([t for g in groups for t in g.required])
    rank = f"ts_rank_cd(%s::float4[], c.fts, {rank_sql})"
    weights = [weight] * _TS_WEIGHT_LABELS
    select = (
        f"c.sha256, max({rank}) AS score,"
        f" (array_agg(c.id ORDER BY {rank} DESC, c.id))[1] AS chunk_id",
        [weights, *rank_params, weights, *rank_params],
    )
    return _documents_sql(groups, select=select, among=among)


#: ``ts_rank_cd`` takes one weight per label: D, C, B, A.
_TS_WEIGHT_LABELS = 4


def _carrying_messages_array(documents_sql: str) -> str:
    return (
        "ARRAY(SELECT m2.id FROM (" + documents_sql + ") d"
        " JOIN messages m2 ON " + carries_document_sql("m2", "d.sha256") + ")"
    )


def message_match_sql(parsed: ParsedQuery) -> Sql | None:
    """A predicate on ``m``: the message carries a matching document.

    ``None`` when ``matching_documents_sql`` is. See the module docstring
    for why it is spelled ``= ANY(ARRAY(…))``.
    """
    documents = matching_documents_sql(parsed)
    if documents is None:
        return None
    sql, params = documents
    return f"m.id = ANY({_carrying_messages_array(sql)})", params


def message_exclusion_sql(parsed: ParsedQuery) -> Sql | None:
    """A predicate on ``m``: no attachment of the message holds an excluded
    term. ``None`` when the query excludes nothing.

    Reuses ``parsed.excluded_text`` (which already leaves out an exclusion
    beside an ``OR``): ``!!`` turns its ``!a & !b`` into "a or b", so one
    index scan finds every chunk holding an excluded term.
    """
    excluded = parsed.excluded_text
    if not excluded:
        return None
    documents = (
        "SELECT DISTINCT c.sha256 FROM attachment_chunks c"
        f" WHERE c.fts @@ !!{_TYPED_TERM_SQL}"
    )
    return f"m.id <> ALL({_carrying_messages_array(documents)})", [excluded]
