# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""``-from:alice`` in the query language: a "not from" filter (#498).

It used to be free text, which Postgres splits at the colon into
``!'from' & 'alice'``: the word it was meant to exclude was required.
"""
from __future__ import annotations

import pytest

from localmail.search.query import (
    _FIXED_SHAPE_OPERATORS,
    _OPERATORS,
    QueryParseError,
    parse_query,
)
from localmail.search.text_filters import (
    EXCLUDABLE_OPERATORS,
    MAX_EXCLUSIONS,
    Exclusion,
)


def test_every_operator_is_either_excludable_or_refused_when_negated() -> None:
    """A new operator must pick one, or its negation is silently free text."""
    assert EXCLUDABLE_OPERATORS | _FIXED_SHAPE_OPERATORS == _OPERATORS
    assert not EXCLUDABLE_OPERATORS & _FIXED_SHAPE_OPERATORS


@pytest.mark.parametrize("op", sorted(EXCLUDABLE_OPERATORS))
def test_a_negated_text_operator_is_an_exclusion_and_not_text(op: str) -> None:
    parsed = parse_query(f"invoice -{op}:alice")
    assert parsed.filters.excluded == (Exclusion(op, "alice"),)
    assert parsed.free_text == "invoice"


@pytest.mark.parametrize("token, exclusion", [
    ('-from:"Anna Schmidt"', Exclusion("from", "Anna Schmidt")),
    ('-"from:Anna Schmidt"', Exclusion("from", "Anna Schmidt")),
    ("-FROM:Alice", Exclusion("from", "Alice")),
    ("-lang:EN", Exclusion("lang", "en")),
    ("-subject:re:tax", Exclusion("subject", "re:tax")),
    ("-from:o'brien", Exclusion("from", "o'brien")),
])
def test_the_spellings_a_positive_operator_takes(
        token: str, exclusion: Exclusion) -> None:
    assert parse_query(token).filters.excluded == (exclusion,)


def test_exclusions_accumulate_and_leave_the_positive_filter_alone() -> None:
    parsed = parse_query("from:acme -from:bob -from:carol -subject:tax")
    assert parsed.filters.from_substr == "acme"
    assert parsed.filters.excluded == (
        Exclusion("from", "bob"), Exclusion("from", "carol"),
        Exclusion("subject", "tax"))


def test_without_one_nothing_is_excluded() -> None:
    assert parse_query("invoice from:alice -acme").filters.excluded == ()


def test_a_query_of_only_exclusions_has_no_free_text() -> None:
    assert parse_query("-from:alice").free_text == ""


@pytest.mark.parametrize("query", [
    '"-from:alice"',        # a quoted phrase, the way to search for the text
    "-subject:",            # empty, like the positive `subject: meeting` (#378)
    "pre-from:alice",       # a dash inside a word
    "-re:invoice",          # not an operator
    '-"-from:alice"',       # excludes the phrase: only an unquoted dash negates
    '-"-from_me:true"',
])
def test_what_stays_free_text(query: str) -> None:
    parsed = parse_query(query)
    assert parsed.filters.excluded == ()
    assert parsed.free_text == query


def test_an_empty_language_is_refused_like_the_positive_one() -> None:
    with pytest.raises(QueryParseError, match="^lang: empty value not allowed"):
        parse_query("invoice -lang:")


def test_a_doubled_dash_is_refused_rather_than_guessed_at() -> None:
    """``--word`` requires the word to websearch, so it is no exclusion, and
    as free text it would be the silent misreading #498 is about."""
    with pytest.raises(QueryParseError, match=r"^from: .*write -from:"):
        parse_query("invoice --from:alice")


def test_the_number_of_exclusions_is_bounded() -> None:
    """Each is a predicate with its own parameters, and Postgres takes 65,535
    of those: past the bound a query is refused, not a 500."""
    at_the_bound = " ".join(f"-from:p{i}" for i in range(MAX_EXCLUSIONS))
    assert len(parse_query(at_the_bound).filters.excluded) == MAX_EXCLUSIONS
    with pytest.raises(QueryParseError, match=f"at most {MAX_EXCLUSIONS} "):
        parse_query(f"{at_the_bound} -to:one-more")
