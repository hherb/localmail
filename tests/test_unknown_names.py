# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The wording shared by every refusal of a name the server does not know."""
from __future__ import annotations

from localmail.unknown_names import MAX_NAMED, unknown_names_error


def test_known_names_are_no_error() -> None:
    assert unknown_names_error(["b", "a"], supported=["a", "b"], noun="key") is None


def test_no_names_are_no_error() -> None:
    assert unknown_names_error([], supported=[], noun="key") is None


def test_a_near_miss_is_named_with_a_suggestion() -> None:
    assert unknown_names_error(
        ["has_attachments"], supported=["lang", "has_attachment"], noun="argument",
    ) == ("unknown argument 'has_attachments' (did you mean 'has_attachment'?); "
          "supported: has_attachment, lang")


def test_a_far_miss_gets_no_suggestion() -> None:
    assert unknown_names_error(["colour"], supported=["lang"], noun="key") == (
        "unknown key 'colour'; supported: lang")


def test_from_is_not_taken_for_from_me() -> None:
    """An agent that sends HTTP's `from` over MCP wants `from_addr`; being
    pointed at `from_me`, a different question, is worse than no suggestion."""
    error = unknown_names_error(["from"], supported=["from_addr", "from_me"],
                                noun="argument")
    assert error == "unknown argument 'from'; supported: from_addr, from_me"


def test_several_are_all_named_in_order_and_the_noun_is_plural() -> None:
    assert unknown_names_error(["zeta", "beta", "lang"], supported=["lang"],
                               noun="argument") == (
        "unknown arguments 'beta', 'zeta'; supported: lang")


def test_nothing_supported_is_said_in_words() -> None:
    """`list_accounts` takes no argument; "supported: " alone reads as cut off."""
    assert unknown_names_error(["x"], supported=[], noun="argument") == (
        "unknown argument 'x'; supported: none")


def test_a_long_list_is_cut_short_and_counted() -> None:
    """A caller chooses how many names it sends; the answer must not grow
    with them, nor the time spent looking for a suggestion for each."""
    names = [f"n{i:02d}" for i in range(MAX_NAMED + 3)]
    spelled_out = ", ".join(repr(n) for n in names[:MAX_NAMED])
    assert unknown_names_error(names, supported=["lang"], noun="key") == (
        f"unknown keys {spelled_out}, and 3 more; supported: lang")


def test_a_list_of_exactly_the_limit_is_given_whole() -> None:
    names = [f"n{i:02d}" for i in range(MAX_NAMED)]
    error = unknown_names_error(names, supported=["lang"], noun="key")
    assert error is not None and "more" not in error and repr(names[-1]) in error
