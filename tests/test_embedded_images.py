# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Which parts are images embedded in the HTML body (#365). Pure."""
from __future__ import annotations

import resource
import subprocess
import sys

import pytest

from localmail import embedded_images
from localmail.api import sanitize
from localmail.api.sanitize import embedded_image_cids, sanitize_html
from localmail.embedded_images import (
    MAX_EMBEDDED_IMAGE_BYTES,
    Blob,
    cid_map,
    is_embedded,
    mark_embedded,
)

_SHA = "ab" * 32
_OTHER_SHA = "cd" * 32
#: A logo-sized image, and a second one with other bytes.
_BLOBS = {_SHA: Blob(5_000, "image/png"), _OTHER_SHA: Blob(5_000, "image/png")}


def _entry(cid: str | None = None, **extra: object) -> dict[str, object]:
    entry: dict[str, object] = {"filename": "x.png", "sha256": _SHA, **extra}
    if cid is not None:
        entry["content_id"] = cid
    return entry


def _flags(entries: list[dict[str, object]], html: str | None) -> list[bool]:
    return [is_embedded(e) for e in mark_embedded(entries, html, blobs=_BLOBS)]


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
    '<img alt="cid:logo@x" title="cid:logo@x">',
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


def test_a_part_without_a_content_id_beside_a_shown_logo_is_not_embedded() -> None:
    """The remote image names no Content-ID, which must not match "none"."""
    html = '<img src="https://t.example/p.gif"><img src="cid:logo@x">'
    assert embedded_image_cids(html) == {"logo@x"}
    assert _flags([_entry(), _entry("logo@x")], html) == [False, True]


@pytest.mark.parametrize("size, embedded", [
    (0, True),
    (MAX_EMBEDDED_IMAGE_BYTES, True),
    (MAX_EMBEDDED_IMAGE_BYTES + 1, False),
    (None, False),
])
def test_a_photo_sized_or_unmeasured_image_stays_an_attachment(
    size: int | None, embedded: bool,
) -> None:
    """A photo placed in the body is something the sender sent, not
    decoration. An unknown size counts too: never hide what may be a file."""
    blobs = {} if size is None else {_SHA: Blob(size, "image/png")}
    marked = mark_embedded([_entry("logo@x")], '<img src="cid:logo@x">', blobs=blobs)
    assert is_embedded(marked[0]) is embedded


@pytest.mark.parametrize("sha", [None, 5, ["a"]])
def test_a_shown_part_without_a_usable_hash_stays_an_attachment(sha: object) -> None:
    entry = {"filename": "x", "sha256": sha, "content_id": "logo@x"}
    assert mark_embedded([entry], '<img src="cid:logo@x">', blobs=_BLOBS) == [entry]


@pytest.mark.parametrize("filename, mime, embedded", [
    ("x.png", "image/png", True),
    ("attachment", "IMAGE/JPEG", True),
    # Some clients send a shown image under a generic type.
    ("logo.PNG", "application/octet-stream", True),
    ("logo.jpeg", "text/plain", True),
    ("logo.gif", None, True),
    ("contract.pdf", "application/pdf", False),
    ("contract.pdf", "application/octet-stream", False),
    ("attachment", "application/octet-stream", False),
    ("attachment", None, False),
    (None, "text/plain", False),
    (5, None, False),
])
def test_only_an_image_is_embedded(
    filename: object, mime: str | None, embedded: bool,
) -> None:
    """A sender can name any part in an ``<img src>``; a document stays an
    attachment."""
    entry = {"filename": filename, "sha256": _SHA, "content_id": "logo@x"}
    marked = mark_embedded([entry], '<img src="cid:logo@x">',
                           blobs={_SHA: Blob(5_000, mime)})
    assert is_embedded(marked[0]) is embedded


def test_of_two_parts_with_one_content_id_only_the_shown_one_is_embedded() -> None:
    """The reading pane links the last; the other is not shown anywhere."""
    entries = [_entry("logo@x"), _entry("logo@x", sha256=_OTHER_SHA)]
    html = '<img src="cid:logo@x">'
    assert cid_map(entries) == {"logo@x": _OTHER_SHA}
    assert _flags(entries, html) == [False, True]
    assert _flags([_entry("logo@x"), _entry("logo@x")], html) == [True, True]


def test_the_size_limit() -> None:
    assert MAX_EMBEDDED_IMAGE_BYTES == 1_000_000


def test_the_key_is_omitted_when_false_and_the_entry_is_otherwise_kept() -> None:
    before = [_entry("logo@x"), _entry("doc@x")]
    after = mark_embedded(before, '<img src="cid:logo@x">', blobs=_BLOBS)
    assert after == [{**before[0], "embedded": True}, before[1]]
    assert "embedded" not in before[0], "the input must not be mutated"


def test_marking_is_idempotent_and_drops_a_stale_mark() -> None:
    html = '<img src="cid:logo@x">'
    once = mark_embedded([_entry("logo@x")], html, blobs=_BLOBS)
    assert mark_embedded(once, html, blobs=_BLOBS) == once
    assert mark_embedded(once, "<p>edited</p>", blobs=_BLOBS) == [_entry("logo@x")]


@pytest.mark.parametrize("entry", [
    "text", 7, None, ["x"], {"content_id": 5}, {"content_id": ["a"]}, {},
])
def test_a_malformed_entry_passes_through_unchanged(entry: object) -> None:
    """The column has no CHECK; the backfill must not fail on such a row."""
    assert mark_embedded([entry], '<img src="cid:a">', blobs=_BLOBS) == [entry]
    assert is_embedded(entry) is False


@pytest.mark.parametrize("value", ["true", 1, None, False, {}])
def test_only_a_json_true_reads_as_embedded(value: object) -> None:
    assert is_embedded({"embedded": value}) is False


@pytest.mark.parametrize("html", [
    '<img src="cid:logo@x">',
    '<img src="cid:<logo@x>">',
    '<a href="https://x.example/?a>b"><b><img src="cid:logo@x"></b></a>',
    '<b\n><font color=red><img src="cid:logo@x">',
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
    sanitized body really links to it (size aside)."""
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
    assert mark_embedded([_entry()], "<p>x</p>", blobs=_BLOBS) == [_entry()]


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


def test_a_body_past_the_token_cap_embeds_nothing(monkeypatch) -> None:
    html = '<img src="cid:logo@x">'  # tokens: <img, src, "cid:logo@x", ""
    monkeypatch.setattr(sanitize, "MAX_EMBED_SCAN_TOKENS", 4)
    assert embedded_image_cids(html) == {"logo@x"}
    assert embedded_image_cids(html + " two words") == frozenset()


def test_a_body_past_the_length_times_tokens_cap_embeds_nothing(monkeypatch) -> None:
    html = '<img src="cid:logo@x">'  # 4 tokens, see above
    monkeypatch.setattr(sanitize, "MAX_EMBED_SCAN_CHARS_X_TOKENS", 4 * len(html))
    assert embedded_image_cids(html) == {"logo@x"}
    assert embedded_image_cids(html + "=") == frozenset(), "longer, no new token"


def test_a_body_at_both_the_length_and_the_token_cap_is_refused() -> None:
    """One tag with thousands of distinct attributes and then repeats of the
    last: each repeat is compared with every one before it. Inside both caps,
    and 10-15 s of parsing."""
    names = [chr(0x20000 + i) for i in range(19_900)]
    body = "<img " + " ".join(names) + " "
    body += (names[-1] + " ") * ((999_000 - len(body)) // 2) + ">"
    assert len(body) <= sanitize.MAX_EMBED_SCAN_CHARS
    assert sanitize.too_large_to_scan(body)
    assert not sanitize.too_large_to_scan(body[:400_000])


def test_the_caps_admit_real_mail() -> None:
    """The longest newsletter body on the DGX whose parts are all images it
    shows held 787,448 characters; the most among those was 16,756 tags and
    9,824 distinct tokens."""
    assert 16_756 < sanitize.MAX_EMBED_SCAN_TAGS <= 30_000
    assert 9_824 < sanitize.MAX_EMBED_SCAN_TOKENS <= 20_000
    assert 787_448 < sanitize.MAX_EMBED_SCAN_CHARS <= 1_000_000
    # The most of any DGX body inside the other caps.
    assert 709_641 * 12_064 < sanitize.MAX_EMBED_SCAN_CHARS_X_TOKENS <= 10**10


_N = 14_800
#: Bodies inside the length and tag caps that would cost nh3 gigabytes or
#: most of a minute if handed over as they are.
_HOSTILE = {
    "unclosed formatting tags times paragraphs":
        "'<p>' + ''.join(f'<b id={i}>' for i in range(%d)) + '</p>' + '<p>x' * %d" % (_N, _N),
    "distinct attributes on one tag":
        "'<img ' + ' '.join(chr(0x20000 + i) for i in range(200_000)) + '>'",
}


@pytest.mark.skipif(sys.platform != "linux", reason="needs an enforced RLIMIT_AS")
@pytest.mark.parametrize("body", _HOSTILE.values(), ids=_HOSTILE.keys())
def test_a_hostile_body_cannot_exhaust_the_daemon(body: str) -> None:
    """This parse runs when mail arrives. An allocation failure inside nh3
    aborts the process, so it is run in a child with a 2 GB limit."""
    code = (f"from localmail.api.sanitize import embedded_image_cids as f\n"
            f"print(sorted(f({body} + '<img src=\"cid:l@x\">')))")
    limit = 2 << 30
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_AS, (limit, limit)))
    assert done.returncode == 0, done.stderr[-500:]
    assert done.stdout.strip() in ("['l@x']", "[]")


@pytest.mark.skipif(sys.platform != "linux", reason="needs an enforced RLIMIT_AS")
def test_a_hostile_body_that_fills_the_length_cap_is_parsed_in_bounds() -> None:
    """The bodies above are refused or far shorter than the length cap, so
    they say nothing about its value. This one is 900,000 characters of nested
    tags with 14 attributes each, and has to be parsed, not refused."""
    code = (
        "from localmail.api.sanitize import embedded_image_cids as f\n"
        "names = [chr(0x20000 + i) for i in range(9_800)]\n"
        "body = ''.join('<div ' + ' '.join(names[i % 700 * 14:][:14]) + '>'\n"
        "               for i in range(26_000)) + '<img src=\"cid:l@x\">'\n"
        "body += 'x ' * ((900_000 - len(body)) // 2)\n"
        "print(len(body), sorted(f(body)))")
    limit = 2 << 30
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_AS, (limit, limit)))
    assert done.returncode == 0, done.stderr[-500:]
    length, _, cids = done.stdout.strip().partition(" ")
    assert int(length) > 890_000
    assert cids == "['l@x']"


@pytest.mark.parametrize("exc", [KeyboardInterrupt, ValueError])
def test_an_exception_in_the_attribute_filter_is_raised(monkeypatch, exc) -> None:
    """nh3 swallows it and keeps the attribute, unfiltered."""
    def _raise(src: str) -> str | None:
        raise exc("x")

    monkeypatch.setattr(sanitize, "cid_reference", _raise)
    with pytest.raises(exc):
        embedded_image_cids('<img src="cid:logo@x">')
    with pytest.raises(exc):
        sanitize_html('<img src="http://t.example/p.gif">', cid_to_sha={})
