# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The ``from_me:`` query operator (#493).

A fixed-shape operator like ``has:``: no ordinary text spells one, so an
empty, unknown or contradictory value is refused instead of dropped or kept
as free text (#364, #378).
"""
from __future__ import annotations

import pytest

from localmail.search.query import QueryParseError, parse_query


@pytest.mark.parametrize("token, wanted", [
    ("from_me:true", True), ("from_me:false", False),
    ("FROM_ME:True", True), ("from_me:FALSE", False),
    ('from_me:"true"', True),
])
def test_the_operator_sets_the_filter(token: str, wanted: bool) -> None:
    parsed = parse_query(f"invoice {token}")
    assert parsed.filters.from_me is wanted
    assert parsed.free_text == "invoice"


def test_without_the_operator_the_filter_is_unset() -> None:
    assert parse_query("invoice from:me").filters.from_me is None


@pytest.mark.parametrize("value", ["yes", "1", "me", "tru", "true,false"])
def test_an_unknown_value_is_refused_by_name(value: str) -> None:
    with pytest.raises(QueryParseError, match=r"^from_me: expected 'true' or 'false'"):
        parse_query(f"invoice from_me:{value}")


def test_an_empty_value_is_refused_rather_than_searched_for() -> None:
    with pytest.raises(QueryParseError, match=r"^from_me: empty value"):
        parse_query("invoice from_me:")


def test_a_contradiction_is_refused_rather_than_resolved() -> None:
    with pytest.raises(QueryParseError, match="from_me: 'true' and 'false' contradict"):
        parse_query("from_me:true invoice from_me:false")


def test_a_repeat_is_not_a_contradiction() -> None:
    assert parse_query("from_me:false from_me:false").filters.from_me is False


def test_it_is_independent_of_the_from_substring_filter() -> None:
    parsed = parse_query("from:alice from_me:false")
    assert parsed.filters.from_substr == "alice"
    assert parsed.filters.from_me is False
