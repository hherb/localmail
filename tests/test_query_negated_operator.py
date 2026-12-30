# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""A fixed-shape operator with a leading dash is refused by name (#496).

``-from_me:true`` used to be read as free text, which Postgres splits at
the colon: mail holding "from me" was left out and the word "true" was
required, with a 200. Since #364 and #378 a filter is either honoured or
refused; this one was neither.
"""
from __future__ import annotations

import pytest

from localmail.search.query import (
    _FIXED_SHAPE_OPERATORS,
    QueryParseError,
    parse_query,
)

#: One well-formed value per fixed-shape operator.
_A_VALUE = {
    "after": "2026-01-01", "before": "2026-01-01", "has": "attachment",
    "account_id": "7", "folder_id": "7", "from_me": "true",
}


def test_every_fixed_shape_operator_has_a_sample_value() -> None:
    """A new fixed-shape operator must join the refusal test below."""
    assert set(_A_VALUE) == _FIXED_SHAPE_OPERATORS


@pytest.mark.parametrize("op", sorted(_A_VALUE))
def test_a_negated_fixed_shape_operator_is_refused_by_name(op: str) -> None:
    with pytest.raises(QueryParseError, match=rf"^{op}: cannot be negated"):
        parse_query(f"invoice -{op}:{_A_VALUE[op]}")


@pytest.mark.parametrize("token, use", [
    ("-from_me:true", "from_me:false"),
    ("-from_me:false", "from_me:true"),
    ("-FROM_ME:True", "from_me:false"),
    ("-has:attachment", "has:no-attachment"),
    ("-has:no-attachment", "has:attachment"),
])
def test_a_negated_flag_names_the_form_to_write(token: str, use: str) -> None:
    with pytest.raises(QueryParseError) as refusal:
        parse_query(f"invoice {token}")
    assert str(refusal.value).endswith(f"write {use}")


@pytest.mark.parametrize("token, both", [
    ("-has:attachments", "has:attachment or has:no-attachment"),
    ("-has:", "has:attachment or has:no-attachment"),
    ("-from_me:yes", "from_me:true or from_me:false"),
])
def test_a_negated_flag_with_no_known_value_names_both_forms(
        token: str, both: str) -> None:
    with pytest.raises(QueryParseError) as refusal:
        parse_query(f"invoice {token}")
    assert str(refusal.value).endswith(f"write {both}")


@pytest.mark.parametrize("token", ["-after:2026-01-01", "-account_id:7", "-after:"])
def test_an_operator_with_no_opposite_names_none(token: str) -> None:
    with pytest.raises(QueryParseError) as refusal:
        parse_query(token)
    assert "write" not in str(refusal.value)


@pytest.mark.parametrize("token", [
    "--from_me:true",        # a doubled dash is still a dash in front of it
    '-"from_me:true"',       # quotes do not hide an operator, with or without one
    '-from_me:"true"',
])
def test_other_spellings_of_the_negation_are_refused_too(token: str) -> None:
    with pytest.raises(QueryParseError, match=r"^from_me: cannot be negated"):
        parse_query(f"invoice {token}")


def test_a_quoted_phrase_that_starts_with_a_dash_stays_free_text() -> None:
    """The way to search for the literal text: inside quotes a dash is not a
    negation, here or in the free-text reading (#419)."""
    parsed = parse_query('"-from_me:true"')
    assert parsed.free_text == '"-from_me:true"'
    assert parsed.filters.from_me is None


@pytest.mark.parametrize("query", [
    "-from:alice", "-subject:invoice", "-label:work", "-lang:en",
])
def test_a_negated_text_operator_is_still_free_text(query: str) -> None:
    """Not this issue's (#498): these are free text before and after."""
    assert parse_query(query).free_text == query


def test_an_excluded_word_that_is_an_operator_name_stays_a_word() -> None:
    """Without a colon it is not an operator, so the exclusion stands."""
    assert parse_query("meeting -after -has").free_text == "meeting -after -has"


def test_a_dash_inside_a_word_is_not_a_negation() -> None:
    assert parse_query("pre-after:2026").free_text == "pre-after:2026"


def test_a_spaced_dash_before_an_operator_leaves_it_an_operator() -> None:
    parsed = parse_query("invoice - from_me:true")
    assert parsed.filters.from_me is True
    assert parsed.free_text == "invoice"
