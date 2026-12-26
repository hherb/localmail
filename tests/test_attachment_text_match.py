# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""#475: ``attachment_text_match`` — which documents a keyword query
matches, composed from per-chunk matches."""

from __future__ import annotations

import pytest

from localmail.search import arms
from localmail.search.attachment_text_match import (
    _MAX_CHAIN_TERMS, MAX_QUERY_TERMS, carries_document_sql,
    matching_documents_sql, message_exclusion_sql, message_match_sql,
    ranked_documents_sql,
)
from localmail.search.query import ParsedQuery, parse_query
from tests._attachment_text_corpus import (
    seed_account, seed_document, seed_message, sha_of,
)


def _matched(conn, parsed: ParsedQuery) -> set[bytes]:
    composed = matching_documents_sql(parsed)
    if composed is None:
        return set()
    sql, params = composed
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return {bytes(sha) for (sha,) in cur.fetchall()}


# --- pure ---------------------------------------------------------------

@pytest.mark.parametrize("query", ["-acme", "", "...", '"', "-a -b"])
def test_a_query_with_no_positive_term_composes_no_match(query: str) -> None:
    # Such a query would otherwise match every document lacking a word.
    parsed = parse_query(query)
    assert matching_documents_sql(parsed) is None
    assert message_match_sql(parsed) is None
    assert ranked_documents_sql(parsed, weight=1.0, among=None) is None


def test_no_exclusion_is_composed_without_an_excluded_term() -> None:
    assert message_exclusion_sql(parse_query("a b")) is None
    assert message_exclusion_sql(parse_query("a -b")) is not None


@pytest.mark.parametrize("parsed", [
    parse_query("a"),
    parse_query('a b OR "c d" -e'),
    ParsedQuery(free_text="a -b", expansion_terms=["x y", "z"]),
    parse_query(" ".join(f"w{i}" for i in range(_MAX_CHAIN_TERMS + 5))
                + " -x -y"),
    parse_query("a " + " ".join(f"-w{i}" for i in range(MAX_QUERY_TERMS + 1))),
])
def test_every_placeholder_has_its_parameter(parsed: ParsedQuery) -> None:
    for composed in (
        matching_documents_sql(parsed),
        ranked_documents_sql(parsed, weight=0.5, among=None),
        ranked_documents_sql(parsed, weight=0.5, among=[b"\x01" * 32]),
        message_match_sql(parsed),
        message_exclusion_sql(parsed),
    ):
        if composed is None:
            continue
        sql, params = composed
        assert sql.count("%s") == len(params)


def _words(n: int, prefix: str = "") -> list[str]:
    return [f"{prefix}w{i:05d}" for i in range(n)]


#: Query shapes of ``n`` terms: all required, all alternatives, and one
#: required word with the rest excluded.
_LONG_SHAPES = {
    "required": lambda n: " ".join(_words(n)),
    "alternatives": lambda n: " OR ".join(_words(n)),
    "excluded": lambda n: "keep " + " ".join(_words(n - 1, "-")),
}


def _composed(parsed: ParsedQuery) -> list[tuple[str, list]]:
    """Every statement this module composes for ``parsed``, runnable."""
    out = []
    documents = matching_documents_sql(parsed)
    if documents is not None:
        out.append(documents)
    ranked = ranked_documents_sql(parsed, weight=1.0, among=None)
    if ranked is not None:
        out.append(ranked)
    for predicate in (message_match_sql(parsed), message_exclusion_sql(parsed)):
        if predicate is not None:
            out.append(("SELECT m.id FROM messages m WHERE " + predicate[0],
                        predicate[1]))
    return out


def _nesting(sql: str) -> int:
    depth = deepest = 0
    for char in sql:
        if char == "(":
            depth += 1
            deepest = max(deepest, depth)
        elif char == ")":
            depth -= 1
    return deepest


@pytest.mark.parametrize("shape", _LONG_SHAPES)
def test_nesting_does_not_grow_with_the_number_of_terms(shape: str) -> None:
    # Postgres' parser refuses a statement nested about 720 deep ("memory
    # exhausted"), which a pasted page reached at one level per term.
    some = _composed(parse_query(_LONG_SHAPES[shape](_MAX_CHAIN_TERMS * 2)))
    most = _composed(parse_query(_LONG_SHAPES[shape](MAX_QUERY_TERMS)))
    assert some and len(some) == len(most)
    assert [_nesting(sql) for sql, _ in most] == [
        _nesting(sql) for sql, _ in some]


def test_a_repeated_term_is_looked_up_once() -> None:
    composed = matching_documents_sql(parse_query("a b a -c -c a"))
    assert composed is not None
    assert sorted(composed[1]) == sorted(
        matching_documents_sql(parse_query("a b -c"))[1])


def test_past_the_term_limit_attachment_text_is_not_searched() -> None:
    at_limit = parse_query(" ".join(_words(MAX_QUERY_TERMS)))
    past_it = parse_query(" ".join(_words(MAX_QUERY_TERMS + 1)))
    assert matching_documents_sql(at_limit) is not None
    assert matching_documents_sql(past_it) is None
    assert message_match_sql(past_it) is None
    assert ranked_documents_sql(past_it, weight=1.0, among=None) is None
    # Counted over the whole query, and after repeats are dropped.
    assert matching_documents_sql(parse_query(
        " OR ".join(_words(MAX_QUERY_TERMS // 2))
        + " OR keep " + " ".join(_words(MAX_QUERY_TERMS // 2, "-")))) is None
    assert matching_documents_sql(parse_query(
        " ".join(_words(MAX_QUERY_TERMS) * 2))) is not None


def test_an_expansion_term_is_read_as_plain_words() -> None:
    composed = matching_documents_sql(
        ParsedQuery(free_text="a", expansion_terms=["x -y"]))
    assert composed is not None
    sql, params = composed
    assert "plainto_tsquery('simple', %s)" in sql
    assert "x -y" in params


def test_arm_4_joins_through_the_shared_containment_rule() -> None:
    # One spelling of "this message carries that document".
    import inspect
    assert carries_document_sql("m", "rc.chunk_sha256") == (
        "m.attachments @> jsonb_build_array("
        "jsonb_build_object('sha256', encode(rc.chunk_sha256, 'hex')))")
    assert "carries_document_sql(" in inspect.getsource(
        arms.arm_vector_attachment_chunks)


# --- against Postgres ----------------------------------------------------

_DOCS = {
    "a": "a", "b": "b", "ab": "a b", "c": "c", "cd": "c d", "abcd": "a b c d",
    "phrase": "the tax invoice with gst", "phrase_apart": "invoice for tax gst",
    "gst": "gst only", "code": "receipt QX7-KLM paid", "code_split": "qx7 klm",
    "eticket": "your e-ticket", "bc_phrase": "a then b c", "or_a": "or a",
    "or_b": "or b", "a_or_b": "a or b", "other": "zzz",
}

_QUERIES = [
    "a b", "a OR b", "a b OR c -d", '"tax invoice" gst', 'a -"b c"', "--a",
    "QX7-KLM", "qx7-klm", "e-ticket", "a ... b", "a or or b", "or a", "a or",
    '"a or b"', "a -b", "gst", "nomatch", "a OR nomatch",
    "a -c -d", 'a -"b c" -d OR gst -only', "a a b",
]


@pytest.fixture
def docs(db_conn) -> dict[str, bytes]:
    out = {label: seed_document(db_conn, label, [text])
           for label, text in _DOCS.items()}
    db_conn.commit()
    return out


@pytest.mark.parametrize("query", _QUERIES)
def test_one_chunk_documents_match_exactly_as_postgres_reads_the_query(
    db_conn, docs, query: str,
) -> None:
    """The grouping in ``query.term_groups`` is bound to Postgres' own parse:
    for a document that fits one chunk the two must agree."""
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT sha256 FROM attachment_chunks"
            " WHERE to_tsvector('simple', text)"
            " @@ websearch_to_tsquery('simple', %s)", (query,))
        expected = {bytes(sha) for (sha,) in cur.fetchall()}
    assert _matched(db_conn, parse_query(query)) == expected


def test_the_differential_is_not_vacuous(db_conn, docs) -> None:
    assert _matched(db_conn, parse_query("a b")) == {
        docs["ab"], docs["abcd"], docs["bc_phrase"], docs["a_or_b"]}


def test_an_alternative_an_empty_document_satisfies_is_skipped(
    db_conn, docs,
) -> None:
    # `a OR -b` is `a | !b` to Postgres: every document without `b`. Here
    # only the alternative with a required term is kept.
    assert _matched(db_conn, parse_query("a OR -zzz")) == _matched(
        db_conn, parse_query("a"))


@pytest.mark.parametrize("query, same_as", [("²", None), ("a ²", "a")])
def test_a_term_with_no_lexeme_is_ignored_as_postgres_ignores_it(
    db_conn, docs, query: str, same_as: str | None,
) -> None:
    expected = set() if same_as is None else _matched(
        db_conn, parse_query(same_as))
    assert _matched(db_conn, parse_query(query)) == expected


def test_words_in_different_chunks_of_one_document_match(db_conn) -> None:
    far = seed_document(db_conn, "far", {0: "alpha here", 3: "omega there"})
    seed_document(db_conn, "only_alpha", ["alpha"])
    seed_document(db_conn, "only_omega", ["omega"])
    db_conn.commit()
    # Per document, never across documents.
    assert _matched(db_conn, parse_query("alpha omega")) == {far}
    # An excluded word anywhere in the document excludes it.
    assert _matched(db_conn, parse_query("alpha -omega")) == {
        sha_of("only_alpha")}


def test_a_synonym_carrying_syntax_is_plain_words(db_conn) -> None:
    # As `plainto_tsquery` reads each: `e-mail` is its compound, `x or y`
    # three required words (no operator), `-foo` the word foo (no negation).
    hyphen = seed_document(db_conn, "hyphen", ["send an e-mail today"])
    ored = seed_document(db_conn, "ored", ["x or y"])
    dashed = seed_document(db_conn, "dashed", ["foo bar"])
    seed_document(db_conn, "x_alone", ["x"])
    seed_document(db_conn, "none", ["nothing relevant"])
    db_conn.commit()
    parsed = ParsedQuery(free_text="zzzz",
                         expansion_terms=["e-mail", "x or y", "-foo", '"'])
    assert _matched(db_conn, parsed) == {hyphen, ored, dashed}


def test_ranked_documents_report_their_best_chunk(db_conn) -> None:
    doc = seed_document(db_conn, "ranked", {
        0: "nothing here", 1: "trimaran", 2: "trimaran trimaran trimaran"})
    other = seed_document(db_conn, "other", ["trimaran"])
    db_conn.commit()
    parsed = parse_query("trimaran")

    def run(among):
        composed = ranked_documents_sql(parsed, weight=1.0, among=among)
        assert composed is not None
        with db_conn.cursor() as cur:
            cur.execute(*composed)
            return {bytes(sha): (score, chunk_id)
                    for sha, score, chunk_id in cur.fetchall()}

    everything = run(None)
    assert set(everything) == {doc, other}
    with db_conn.cursor() as cur:
        cur.execute("SELECT id FROM attachment_chunks WHERE sha256 = %s"
                    " AND chunk_idx = 2", (doc,))
        densest = cur.fetchone()[0]
    assert everything[doc][1] == densest
    assert everything[doc][0] > 0
    # Restricted to a caller's documents.
    assert set(run([other])) == {other}
    assert run([]) == {}


def test_ranking_weights_scale_the_score(db_conn) -> None:
    seed_document(db_conn, "w", ["trimaran"])
    db_conn.commit()
    scores = []
    for weight in (1.0, 0.5):
        composed = ranked_documents_sql(
            parse_query("trimaran"), weight=weight, among=None)
        assert composed is not None
        with db_conn.cursor() as cur:
            cur.execute(*composed)
            scores.append(cur.fetchone()[1])
    assert scores[1] == pytest.approx(scores[0] * 0.5)


# --- long queries (review of #477) ---------------------------------------

@pytest.mark.parametrize("shape", _LONG_SHAPES)
def test_postgres_accepts_the_longest_query_that_is_searched(
    db_conn, shape: str,
) -> None:
    composed = _composed(parse_query(_LONG_SHAPES[shape](MAX_QUERY_TERMS)))
    assert composed
    with db_conn.cursor() as cur:
        for sql, params in composed:
            cur.execute(sql, params)
            cur.fetchall()


def test_terms_past_the_chain_are_still_required(db_conn) -> None:
    # The chain takes the longest terms; the short ones are tested in one
    # pass over what it leaves. A document lacking one of either kind, or
    # holding them in different chunks, is judged the same as before.
    long_words = [f"longword{i:02d}" for i in range(_MAX_CHAIN_TERMS)]
    short_words = [f"s{i}" for i in range(6)]
    full = seed_document(db_conn, "full", {
        0: " ".join(long_words), 2: " ".join(short_words[:3]),
        5: " ".join(short_words[3:])})
    seed_document(db_conn, "lacks_a_short_word", [
        " ".join(long_words + short_words[:-1])])
    seed_document(db_conn, "lacks_a_long_word", [
        " ".join(long_words[1:] + short_words)])
    db_conn.commit()
    query = " ".join(short_words + long_words)
    assert _matched(db_conn, parse_query(query)) == {full}
    # A term with no lexeme among the short ones is ignored there too.
    assert _matched(db_conn, parse_query(query + " ²")) == {full}
    assert _matched(db_conn, parse_query(query + " -s5")) == set()


def test_an_exclusion_past_the_term_limit_still_excludes(db_conn) -> None:
    # An excluded word may not be dropped, however many there are. Four
    # times the limit, because the per-term form still parses just past it
    # (it fails with "stack depth limit exceeded" by 8,000 terms).
    account = seed_account(db_conn)
    zebra = seed_document(db_conn, "zebra", ["a zebra crossing"])
    plain = seed_document(db_conn, "plain", ["a pelican crossing"])
    with_zebra = seed_message(db_conn, account, "z",
                              attachments=[("z.pdf", zebra)])
    without = seed_message(db_conn, account, "p",
                           attachments=[("p.pdf", plain)])
    db_conn.commit()
    excluded = " ".join(_words(4 * MAX_QUERY_TERMS, "-")) + " -zebra"
    predicate = message_exclusion_sql(parse_query("crossing " + excluded))
    assert predicate is not None
    with db_conn.cursor() as cur:
        cur.execute("SELECT m.id FROM messages m WHERE " + predicate[0],
                    predicate[1])
        assert {mid for (mid,) in cur.fetchall()} == {without}
    assert with_zebra != without
