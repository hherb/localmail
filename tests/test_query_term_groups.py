# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""#475: ``term_groups`` reads the free text the way
``websearch_to_tsquery`` groups it (checked against Postgres 18.4; the
differential test in ``test_attachment_text_match.py`` binds the two)."""

from __future__ import annotations

import pytest

from localmail.search.query import TermGroup, term_groups

G = TermGroup


@pytest.mark.parametrize("text, expected", [
    ("a b", [G(("a", "b"), ())]),
    ("a b OR c -d", [G(("a", "b"), ()), G(("c",), ("d",))]),
    ('"tax invoice" gst', [G(('"tax invoice"', "gst"), ())]),
    ('a -"b c" d', [G(("a", "d"), ('"b c"',))]),
    # A leading `or` is a word to Postgres, and so is a trailing one.
    ("or a", [G(("or", "a"), ())]),
    ("a or", [G(("a", "or"), ())]),
    ("a or or b", [G(("a",), ()), G(("or", "b"), ())]),
    ("a OR b OR c", [G(("a",), ()), G(("b",), ()), G(("c",), ())]),
    # A token with no word in it still counts as the operand an `or` follows.
    ("... or a", [G(("a",), ())]),
    ("a or ... b", [G(("a",), ()), G(("b",), ())]),
    # Each leading dash negates once.
    ("--a", [G(("a",), ())]),
    ("---a", [G((), ("a",))]),
    ("-acme", [G((), ("acme",))]),
    ("QX7-KLM", [G(("QX7-KLM",), ())]),
    # A quoted `or` is a word.
    ('"a or b"', [G(('"a or b"',), ())]),
    ('a "or" b', [G(("a", '"or"', "b"), ())]),
    ("", []),
    ("...", []),
    ('"', []),
])
def test_term_groups(text: str, expected: list[TermGroup]) -> None:
    assert term_groups(text) == expected


def test_a_group_left_with_no_term_is_not_returned() -> None:
    # `...` is the whole second alternative, and it holds no word.
    assert term_groups("a OR ...") == [G(("a",), ())]
