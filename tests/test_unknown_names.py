# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The wording shared by every refusal of a name the server does not know."""
from __future__ import annotations

from localmail.unknown_names import unknown_names_error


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
