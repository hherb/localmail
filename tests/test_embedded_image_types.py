# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""When an embedded-image mark rests on a MIME type (#487).

``backfill-embedded-attachments`` has only the blob row's type to hand, which
is the type of whichever mail brought those bytes first. ``parts_resting_on_type``
says for which messages that matters, so only those are re-read for each
part's own type.
"""
from __future__ import annotations

from typing import Any

import pytest

from localmail.embedded_images import (
    MAX_EMBEDDED_IMAGE_BYTES,
    Blob,
    mark_embedded,
    mark_shown,
    parts_resting_on_type,
    shown_parts,
)

_SHA = "ab" * 32
_OTHER_SHA = "cd" * 32
_HTML = '<img src="cid:logo@x">'
#: Every kind of type a blob row or a part can carry.
_TYPES: tuple[str | None, ...] = ("image/png", "text/plain", None)


def _entry(filename: object = "attachment", cid: str | None = "logo@x",
           sha: object = _SHA) -> dict[str, object]:
    entry: dict[str, object] = {"filename": filename, "sha256": sha}
    if cid is not None:
        entry["content_id"] = cid
    return entry


def test_shown_parts_are_the_content_id_and_hash_of_what_the_body_shows() -> None:
    entries = [_entry(cid="logo@x"), _entry(cid="other@x", sha=_OTHER_SHA),
               _entry(cid=None)]
    assert shown_parts(entries, _HTML) == {("logo@x", _SHA)}
    assert shown_parts(entries, None) == frozenset()
    assert shown_parts([_entry(cid=None)], _HTML) == frozenset()


@pytest.mark.parametrize("html", [_HTML, "<p>no image</p>", None])
@pytest.mark.parametrize("mime", _TYPES)
def test_marking_in_two_steps_is_marking_in_one(html, mime) -> None:
    """``mark_embedded`` is the two steps composed, so a caller that needs
    ``shown_parts`` for something else scans the HTML once."""
    entries = [_entry(), _entry("logo.png"), _entry("doc.pdf", cid="doc@x"), "odd"]
    blobs = {_SHA: Blob(5_000, mime)}
    assert mark_shown(entries, shown_parts(entries, html), blobs=blobs) == (
        mark_embedded(entries, html, blobs=blobs))


#: (entry, size of its bytes or None for "no blob row", whether a MIME type
#: decides its mark)
_CASES: list[tuple[Any, int | None, bool]] = [
    # Shown, small, and nothing but the type says what it is.
    (_entry("attachment"), 5_000, True),
    (_entry("report.pdf"), 5_000, True),
    (_entry(None), 5_000, True),
    (_entry(7), 5_000, True),
    (_entry("attachment"), MAX_EMBEDDED_IMAGE_BYTES, True),
    # Its file name already says it is an image.
    (_entry("logo.png"), 5_000, False),
    (_entry("LOGO.JPG"), 5_000, False),
    # Never embedded, whatever its type.
    (_entry("attachment"), MAX_EMBEDDED_IMAGE_BYTES + 1, False),
    (_entry("attachment"), None, False),
    (_entry("attachment", cid="other@x"), 5_000, False),
    (_entry("attachment", cid=None), 5_000, False),
    (_entry("attachment", sha=5), 5_000, False),
    ("not an entry", 5_000, False),
]


@pytest.mark.parametrize("entry, size, decides", _CASES)
@pytest.mark.parametrize("mime", _TYPES)
def test_a_mark_rests_on_a_type_only_for_a_small_shown_part_without_an_image_name(
    entry, size, decides, mime,
) -> None:
    """Whatever type the blob row happens to carry: the question is whether a
    type *could* decide, since the row's may be another mail's."""
    blobs = {} if size is None else {_SHA: Blob(size, mime)}
    shown = shown_parts([entry], _HTML)
    assert bool(parts_resting_on_type([entry], shown, blobs=blobs)) is decides


@pytest.mark.parametrize("entry, size, decides", _CASES)
def test_the_type_changes_the_mark_exactly_where_the_mark_rests_on_it(
    entry, size, decides,
) -> None:
    """The differential that makes skipping the re-read safe: where
    ``parts_resting_on_type`` says no, no type gives another answer; where it says
    yes, some type does (so it is not broader than it has to be)."""
    shown = shown_parts([entry], _HTML)
    answers = {
        repr(mark_shown([entry], shown,
                        blobs={} if size is None else {_SHA: Blob(size, mime)}))
        for mime in _TYPES
    }
    assert (len(answers) > 1) is decides


def test_the_parts_resting_on_a_type_are_named_by_their_hash() -> None:
    """Lower-case, as a mail's own parts are keyed (``part_blobs``), so the
    caller can ask whether the mail holds each of them."""
    entries = [_entry("logo.png"), _entry("attachment", sha=_OTHER_SHA.upper()),
               "odd"]
    blobs = {_SHA: Blob(5_000, "text/plain"), _OTHER_SHA: Blob(5_000, None)}
    # Both carry the id; the reading pane (and so the rule) follows the last.
    shown = shown_parts(entries, _HTML)
    assert parts_resting_on_type(entries, shown, blobs=blobs) == {_OTHER_SHA}
    assert parts_resting_on_type(entries[:1], shown_parts(entries[:1], _HTML),
                                 blobs=blobs) == frozenset()


def test_an_upper_case_hash_is_looked_up_like_the_marking_does() -> None:
    entry = _entry("attachment", sha=_SHA.upper())
    shown = shown_parts([entry], _HTML)
    assert parts_resting_on_type(
        [entry], shown, blobs={_SHA: Blob(5_000, "text/plain")}) == {_SHA}
