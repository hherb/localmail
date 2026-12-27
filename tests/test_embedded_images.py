# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Which parts are images embedded in the HTML body (#365). Pure."""
from __future__ import annotations

import pytest

from localmail import embedded_images
from localmail.api import sanitize
from localmail.api.sanitize import embedded_image_cids, sanitize_html
from localmail.embedded_images import is_embedded, mark_embedded

_SHA = "ab" * 32


def _entry(cid: str | None = None, **extra: object) -> dict[str, object]:
    entry: dict[str, object] = {"filename": "x.png", "sha256": _SHA, **extra}
    if cid is not None:
        entry["content_id"] = cid
    return entry


def _flags(entries: list[dict[str, object]], html: str | None) -> list[bool]:
    return [is_embedded(e) for e in mark_embedded(entries, html)]


@pytest.mark.parametrize("html", [
    '<img src="cid:logo@x">',
    '<IMG SRC="CID:logo@x">',
    "<img src='cid:&lt;logo@x&gt;'>",
    '<table><tr><td><font><img alt="" src="cid:logo@x"></table>',
    # Outlook: a conditional comment beside the real image.
    '<!--[if gte vml 1]><v:imagedata src="cid:logo@x"/><![endif]-->'
    '<![if !vml]><img src="cid:logo@x"><![endif]>',
])
def test_an_image_the_body_shows_is_embedded(html: str) -> None:
    assert _flags([_entry("logo@x")], html) == [True]


@pytest.mark.parametrize("html", [
    None,
    "",
    "<p>no reference</p>",
    "<p>cid:logo@x</p>",
    '<a href="cid:logo@x">open</a>',
    '<td background="cid:logo@x">',
    '<p style="background:url(cid:logo@x)">',
    '<!-- <img src="cid:logo@x"> -->',
    '<img src="cid:other@x">',
    # Differs only by case: the reading pane would not show it either.
    '<img src="cid:LOGO@x">',
])
def test_anything_else_stays_an_attachment(html: str | None) -> None:
    assert _flags([_entry("logo@x")], html) == [False]


def test_a_pdf_with_an_unreferenced_content_id_stays_an_attachment() -> None:
    """2,033 of 9,228 PDFs on the Mac carry a Content-ID; the id alone says
    nothing."""
    html = '<img src="cid:logo@x">'
    assert _flags([_entry("report@x"), _entry("logo@x")], html) == [False, True]


def test_ids_match_whole_not_by_prefix() -> None:
    html = '<img src="cid:part10">'
    assert _flags([_entry("part1"), _entry("part10")], html) == [False, True]


def test_a_part_without_a_content_id_is_never_embedded() -> None:
    assert _flags([_entry()], '<img src="cid:logo@x">') == [False]


def test_the_key_is_omitted_when_false_and_the_entry_is_otherwise_kept() -> None:
    before = [_entry("logo@x"), _entry("doc@x")]
    after = mark_embedded(before, '<img src="cid:logo@x">')
    assert after == [{**before[0], "embedded": True}, before[1]]
    assert "embedded" not in before[0], "the input must not be mutated"


def test_marking_is_idempotent_and_drops_a_stale_mark() -> None:
    html = '<img src="cid:logo@x">'
    once = mark_embedded([_entry("logo@x")], html)
    assert mark_embedded(once, html) == once
    assert mark_embedded(once, "<p>edited</p>") == [_entry("logo@x")]


@pytest.mark.parametrize("entry", [
    "text", 7, None, ["x"], {"content_id": 5}, {"content_id": ["a"]}, {},
])
def test_a_malformed_entry_passes_through_unchanged(entry: object) -> None:
    """The column has no CHECK; the backfill must not fail on such a row."""
    assert mark_embedded([entry], '<img src="cid:a">') == [entry]
    assert is_embedded(entry) is False


@pytest.mark.parametrize("value", ["true", 1, None, False, {}])
def test_only_a_json_true_reads_as_embedded(value: object) -> None:
    assert is_embedded({"embedded": value}) is False


@pytest.mark.parametrize("html", [
    '<img src="cid:logo@x">',
    '<img src="cid:<logo@x>">',
    '<form><img src="cid:logo@x"></form>',
    '<noscript><img src="cid:logo@x"></noscript>',
    '<svg><img src="cid:logo@x"></svg>',
    '<image src="cid:logo@x">',
    '<img src=" cid:logo@x">',
    '<img src="cid:logo%40x">',
    '<img src="x" src="cid:logo@x">',
    '<img src="data:image/png;base64,AAAA">',
])
def test_embedded_means_exactly_what_the_sanitizer_shows(html: str) -> None:
    """One reading of a ``cid:`` reference: a part counts as embedded iff the
    sanitized body really links to it."""
    shown = _SHA in sanitize_html(html, cid_to_sha={"logo@x": _SHA})
    assert _flags([_entry("logo@x")], html) == [shown]


def test_the_sanitizer_and_the_classifier_share_the_extraction(monkeypatch) -> None:
    monkeypatch.setattr(sanitize, "cid_reference", lambda src: "sentinel")
    html = '<img src="cid:logo@x">'
    assert embedded_image_cids(html) == {"sentinel"}
    assert _SHA in sanitize_html(html, cid_to_sha={"sentinel": _SHA})


def test_no_html_is_parsed_when_no_part_has_a_content_id(monkeypatch) -> None:
    def _refuse(html: str) -> frozenset[str]:
        raise AssertionError("parsed the body for nothing")

    monkeypatch.setattr(embedded_images, "embedded_image_cids", _refuse)
    assert mark_embedded([_entry()], "<p>x</p>") == [_entry()]


def test_a_body_past_the_length_cap_embeds_nothing(monkeypatch) -> None:
    html = '<img src="cid:logo@x">'
    monkeypatch.setattr(sanitize, "MAX_EMBED_SCAN_CHARS", len(html))
    assert embedded_image_cids(html) == {"logo@x"}
    assert embedded_image_cids(html + " ") == frozenset()


def test_a_body_past_the_tag_cap_embeds_nothing(monkeypatch) -> None:
    monkeypatch.setattr(sanitize, "MAX_EMBED_SCAN_TAGS", 2)
    html = '<p><img src="cid:logo@x">'
    assert embedded_image_cids(html) == {"logo@x"}
    assert embedded_image_cids(html + "<br>") == frozenset()


def test_the_caps_admit_real_mail_and_bound_the_parse() -> None:
    """The largest body with attachments on the DGX held 16,756 tags; parse
    time grows with the square of the nesting depth (30,000 took 3 s)."""
    assert 16_756 < sanitize.MAX_EMBED_SCAN_TAGS <= 30_000
    assert 250_000 < sanitize.MAX_EMBED_SCAN_CHARS <= 500_000
