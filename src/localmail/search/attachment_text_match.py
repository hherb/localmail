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

Four known imprecisions. An OR-ed alternative with no required term
(``a OR -b``) is skipped, since an empty document satisfies it and it would
match every document lacking a word (``names_match_sql`` turns the names
half off for the same reason). ``term_groups`` reads an ``or`` glued to
what follows (``or"b"``) as a word where Postgres reads an operator. It
reads ``-a"b c"`` as one excluded term where Postgres excludes ``a`` and
requires the phrase. And a query of more than ``MAX_QUERY_TERMS`` terms
does not search attachment text; its ``-word`` exclusions still apply to
it.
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


@dataclass(frozen=True)
class _Group:
    """One alternative: every required term, and no excluded one."""
    required: tuple[_Term, ...]
    excluded: tuple[_Term, ...]


def _groups(parsed: ParsedQuery) -> list[_Group]:
    """The alternatives that can match a document: the free text's groups
    that require something, then one single-term group per synonym.

    A term repeated within a group counts once. No alternative at all past
    ``MAX_QUERY_TERMS`` terms: every caller then composes no attachment
    match, as for a query with no positive term.
    """
    groups = [
        _Group(tuple(_Term(t, _TYPED_TERM_SQL)
                     for t in dict.fromkeys(g.required)),
               tuple(_Term(t, _TYPED_TERM_SQL)
                     for t in dict.fromkeys(g.excluded)))
        for g in term_groups(parsed.free_text) if g.required
    ]
    groups.extend(
        _Group((_Term(term, _SYNONYM_SQL),), ())
        for term in parsed.expansion_terms
    )
    terms = sum(len(g.required) + len(g.excluded) for g in groups)
    return groups if terms <= MAX_QUERY_TERMS else []


def _any_of(terms: Sequence[_Term]) -> Sql:
    """One tsquery matching a chunk that holds any of ``terms``."""
    sql = " || ".join(t.tsquery_sql for t in terms)
    return f"({sql})", [t.text for t in terms]


_CHUNKS = "attachment_chunks c"

#: How many of a group's required terms are looked up as a chain; the
#: rest are tested in one pass over the documents the chain leaves. Each
#: chain step nests a subquery, and Postgres' parser refuses a statement
#: ("memory exhausted") at about 720 of them, which a pasted page reached.
_MAX_CHAIN_TERMS = 32

#: Past this many terms (repeats counted once) a query does not search
#: attachment text. Every term is a parameter several times over and a
#: link in a ``||`` or ``UNION`` list, and Postgres refuses those too
#: ("stack depth limit exceeded") somewhere between 3,000 and 8,000 terms
#: at the default ``max_stack_depth``.
MAX_QUERY_TERMS = 2000

#: "Any excluded term" for an exclusion of more than ``MAX_QUERY_TERMS``
#: terms, which may not be dropped: the whole exclusion negated. One
#: parameter and no index, and it parses as far as the message's own
#: exclusion does (8,000 terms measured, not 20,000).
_NEGATED_EXCLUSION_SQL = "!!websearch_to_tsquery('simple', %s)"


def _among_sql(among: Sequence[bytes] | None) -> Sql:
    """``AND`` this onto a chunk scan to read only those documents."""
    if among is None:
        return "", []
    return " AND c.sha256 = ANY(%s)", [list(among)]


def _group_documents(group: _Group, among: Sequence[bytes] | None) -> Sql:
    """The documents one alternative matches: every required term in some
    chunk, no excluded term in any.

    A chain: the first term is looked up archive-wide, and each later one
    only among the documents that hold every term before it. Looking each
    term up archive-wide and intersecting afterwards cost the sum of the
    words' posting lists even when nothing matched: measured on the DGX
    archive, 411 ms for a ten-word question and 2.9 s for a pasted
    paragraph.

    The longest term goes first. Which one does decides the cost (after a
    rare word few documents are left to read), nothing here knows how rare
    a word is, and the short words are the common ones.

    Only the ``_MAX_CHAIN_TERMS`` longest are chained. The rest are tested
    together, one ``bool_or`` each, over the chunks of the documents the
    chain leaves, so the statement's nesting stops growing with the query.
    The excluded terms are one test for the same reason.

    A term whose tsquery is empty (``²``, ``½``: a "word" to Python with no
    lexeme to Postgres) is ignored, as Postgres ignores it inside a whole
    query: ``OR numnode(…) = 0`` lets every document through its step (the
    planner folds it away for an ordinary term). A group of nothing but
    such terms would then be "every document", so the group also needs one
    term that has a lexeme.
    """
    among_sql, among_params = _among_sql(among)
    several = len(group.required) > 1

    def holds(term: _Term) -> Sql:
        q = term.tsquery_sql
        if not several:
            return f"c.fts @@ {q}", [term.text]
        return f"(c.fts @@ {q} OR numnode({q}) = 0)", [term.text, term.text]

    sql = ""
    params: list[Any] = []
    longest_first = sorted(group.required, key=lambda t: -len(t.text))
    chained = longest_first[:_MAX_CHAIN_TERMS]
    for position, term in enumerate(chained):
        holds_sql, holds_params = holds(term)
        if position == 0:
            sql = (f"SELECT DISTINCT c.sha256 FROM {_CHUNKS}"
                   f" WHERE {holds_sql}{among_sql}")
            params = [*holds_params, *among_params]
        else:
            sql = (f"SELECT DISTINCT c.sha256 FROM {_CHUNKS}"
                   f" WHERE {holds_sql} AND c.sha256 = ANY(ARRAY({sql}))")
            params = [*holds_params, *params]
    rest = [holds(term) for term in longest_first[_MAX_CHAIN_TERMS:]]
    if rest:
        every = " AND ".join(f"bool_or({holds_sql})" for holds_sql, _ in rest)
        sql = (f"SELECT c.sha256 FROM {_CHUNKS}"
               f" WHERE c.sha256 = ANY(ARRAY({sql}))"
               f" GROUP BY c.sha256 HAVING {every}")
        params = [*params, *(p for _, ps in rest for p in ps)]
    if several:
        some_lexeme = " OR ".join(
            f"numnode({t.tsquery_sql}) > 0" for t in group.required)
        sql = f"SELECT g.sha256 FROM ({sql}) g WHERE {some_lexeme}"
        params += [t.text for t in group.required]
    if group.excluded:
        any_sql, any_params = _any_of(group.excluded)
        sql = (f"SELECT x.sha256 FROM ({sql}) x WHERE NOT EXISTS ("
               f"SELECT 1 FROM {_CHUNKS} WHERE c.sha256 = x.sha256"
               f" AND c.fts @@ {any_sql})")
        params += any_params
    return sql, params


def _documents_sql(
    groups: Sequence[_Group], *, among: Sequence[bytes] | None,
) -> Sql:
    """``SELECT sha256 …``: each document some alternative matches, once."""
    parts: list[str] = []
    params: list[Any] = []
    for group in groups:
        group_sql, group_params = _group_documents(group, among)
        parts.append(f"({group_sql})")
        params += group_params
    if len(parts) == 1:
        return f"SELECT d.sha256 FROM {parts[0]} d", params
    return f"SELECT d.sha256 FROM ({' UNION '.join(parts)}) d", params


def carries_document_sql(message_alias: str, sha256_expr: str) -> str:
    """``<message_alias>`` carries the document whose hash is
    ``sha256_expr`` (a ``bytea``). JSONB containment on
    ``messages.attachments``, which ``messages_attachments_gin`` serves; a
    document attached to several messages matches each of them. Shared by
    the vector attachment arm and everything here."""
    return (f"{message_alias}.attachments @> jsonb_build_array("
            f"jsonb_build_object('sha256', encode({sha256_expr}, 'hex')))")


def matching_documents_sql(parsed: ParsedQuery) -> Sql | None:
    """``SELECT d.sha256 …``: the documents ``parsed`` matches by keyword.

    ``None`` when the query has nothing a document could be required to
    hold (blank, punctuation, or only ``-word`` terms): composing a
    statement for it would match every document, or none, by accident.
    """
    groups = _groups(parsed)
    if not groups:
        return None
    return _documents_sql(groups, among=None)


def ranked_documents_sql(
    parsed: ParsedQuery, *, weight: float, among: Sequence[bytes] | None,
) -> Sql | None:
    """The matching documents with a score and their best chunk:
    ``SELECT sha256, score, chunk_id …``.

    ``score`` is the best chunk's ``ts_rank_cd`` against the OR of every
    required term, with every label weighted ``weight`` (chunk lexemes are
    unlabelled, so this is how a caller puts them on the body's scale).
    ``chunk_id`` is that chunk, ties to the lowest id; it holds a required
    term, so it is the one to show. Only chunks of matching documents are
    ranked, and each once.

    ``among`` restricts the match to those documents (``None``: all of
    them). Keyword-only with no default, so "every document" is written at
    the call site, not arrived at by leaving an argument out.
    """
    groups = _groups(parsed)
    if not groups:
        return None
    documents_sql, documents_params = _documents_sql(groups, among=among)
    any_sql, any_params = _any_of([t for g in groups for t in g.required])
    sql = (
        "SELECT DISTINCT ON (r.sha256) r.sha256, r.score, r.chunk_id FROM ("
        "SELECT c.sha256, c.id AS chunk_id,"
        f" ts_rank_cd(%s::float4[], c.fts, {any_sql}) AS score"
        f" FROM {_CHUNKS}"
        f" WHERE c.sha256 = ANY(ARRAY({documents_sql}))"
        f" AND c.fts @@ {any_sql}"
        ") r ORDER BY r.sha256, r.score DESC, r.chunk_id"
    )
    weights = [weight] * _TS_WEIGHT_LABELS
    return sql, [weights, *any_params, *documents_params, *any_params]


#: ``ts_rank_cd`` takes one weight per label: D, C, B, A.
_TS_WEIGHT_LABELS = 4


def carrying_messages_sql(
    sha256_expr: str, *, alias: str, columns: str, where_extra: str = "",
) -> str:
    """A ``FROM`` item: the messages carrying the document ``sha256_expr``,
    as ``alias``, with ``columns`` of them (``where_extra``: more conditions
    on ``alias``, beginning with ``AND``).

    ``LATERAL … OFFSET 0`` and not ``JOIN messages ON``: the planner cannot
    reorder it, so the documents always drive and each asks the index for
    its messages. As a plain join it may put ``messages`` outside and test
    every message against every document; measured on the DGX archive, arm
    1 for ``qantas`` (538 documents, estimated at 13) took 3.1 s that way
    and 35 ms this way.
    """
    return (
        f"CROSS JOIN LATERAL (SELECT {columns} FROM messages {alias}"
        f" WHERE {carries_document_sql(alias, sha256_expr)} {where_extra}"
        f" OFFSET 0) {alias}"
    )


def _carrying_messages_array(documents_sql: str) -> str:
    return (
        "ARRAY(SELECT m2.id FROM (" + documents_sql + ") d "
        + carrying_messages_sql("d.sha256", alias="m2", columns="m2.id") + ")"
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

    Reads ``parsed.excluded_text`` (which already leaves out an exclusion
    beside an ``OR``) term by term, and asks for the chunks holding any of
    them. Negating the whole exclusion instead (``!!(!a & !b)``) means the
    same and keeps the index out of it: 105 ms against 5 ms for one common
    word on the DGX archive.
    """
    terms = [_Term(t, _TYPED_TERM_SQL)
             for group in term_groups(parsed.excluded_text)
             for t in group.excluded]
    if not terms:
        return None
    if len(terms) > MAX_QUERY_TERMS:
        any_sql, params = _NEGATED_EXCLUSION_SQL, [parsed.excluded_text]
    else:
        any_sql, params = _any_of(terms)
    documents = (
        f"SELECT DISTINCT c.sha256 FROM {_CHUNKS} WHERE c.fts @@ {any_sql}"
    )
    return f"m.id <> ALL({_carrying_messages_array(documents)})", params
