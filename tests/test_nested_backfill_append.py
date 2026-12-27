# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Which nested entries a stored message still lacks (#484). Pure."""
from __future__ import annotations

from localmail.nested_backfill import entries_to_append

_LOGO = {"filename": "logo.png", "sha256": "ab" * 32, "content_id": "logo@x"}
_PDF = {"filename": "invoice.pdf", "sha256": "cd" * 32}


def test_everything_is_appended_to_a_message_that_holds_none_of_it() -> None:
    assert entries_to_append([_PDF], top_level=[_PDF], nested=[_LOGO]) == [_LOGO]


def test_nothing_is_appended_twice() -> None:
    assert entries_to_append([_PDF, _LOGO], top_level=[_PDF], nested=[_LOGO]) == []


def test_the_embedded_mark_does_not_make_an_entry_a_different_one() -> None:
    """The stored entry carries the mark; the one computed from the mail
    does not yet."""
    stored = [{**_LOGO, "embedded": True}]
    assert entries_to_append(stored, top_level=[], nested=[_LOGO]) == []


def test_entries_are_counted_not_merely_looked_up() -> None:
    """A mail may carry the same image twice under one name and id."""
    twice = [_LOGO, _LOGO]
    assert entries_to_append([_LOGO], top_level=[], nested=twice) == [_LOGO]
    assert entries_to_append(twice, top_level=[], nested=twice) == []


def test_a_stored_top_level_twin_does_not_stand_in_for_the_nested_part() -> None:
    """``mixed[alternative[text, related[html, logo]], logo]``: the writer
    stores two entries for a new message, so an old one holding only the
    top-level copy still lacks the nested one."""
    assert entries_to_append([_LOGO], top_level=[_LOGO], nested=[_LOGO]) == [_LOGO]
    assert entries_to_append([_LOGO, _LOGO], top_level=[_LOGO], nested=[_LOGO]) == []


def test_a_stored_entry_the_parse_no_longer_reproduces_blocks_nothing() -> None:
    """Rows written by early versions kept the angle brackets."""
    legacy = {**_PDF, "content_id": "<pdf@x>"}
    now = {**_PDF, "content_id": "pdf@x"}
    assert entries_to_append([legacy], top_level=[now], nested=[_LOGO]) == [_LOGO]
    assert entries_to_append([legacy, _LOGO], top_level=[now], nested=[_LOGO]) == []


def test_a_different_name_or_id_is_a_different_entry() -> None:
    renamed = {**_LOGO, "filename": "other.png"}
    no_cid = {k: v for k, v in _LOGO.items() if k != "content_id"}
    assert entries_to_append(
        [_LOGO], top_level=[], nested=[renamed, no_cid]) == [renamed, no_cid]


def test_malformed_stored_entries_are_ignored() -> None:
    odd = ["text", 7, None, {"filename": ["x"], "sha256": {"a": 1}}]
    assert entries_to_append(odd, top_level=[], nested=[_LOGO]) == [_LOGO]
