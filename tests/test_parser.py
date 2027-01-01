# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

import email
import email.policy
import hashlib
from datetime import timezone
from email.message import EmailMessage

import pytest

from localmail.parser import (
    _decode_part_text,
    normalize_message_id,
    parse_message,
    parse_attachments,
    parse_attachments_if_nested,
)

from . import _eml


def test_plain_message():
    raw = _eml.plain()
    p = parse_message(raw)

    assert p.message_id == "<plain-123@example.com>"
    assert p.subject == "Hello"
    assert p.from_addr == "alice@example.com"
    assert p.from_name == "Alice"
    assert p.to_addrs == ["bob@example.com"]
    assert p.cc_addrs == []
    assert p.bcc_addrs == []
    assert p.body_text.strip() == "Hello Bob"
    assert p.body_html is None
    assert p.attachments == []
    assert p.date_sent is not None
    assert p.date_sent.tzinfo is not None
    assert p.date_sent.astimezone(timezone.utc).year == 2025
    assert p.raw_bytes == raw
    assert p.size_bytes == len(raw)
    assert p.raw_sha256 == hashlib.sha256(raw).digest()


def test_multipart_alternative_keeps_both_bodies():
    p = parse_message(_eml.multipart_alt())
    assert "Hello (text)" in p.body_text
    assert "<p>Hello (html)</p>" in p.body_html
    assert p.to_addrs == ["bob@example.com", "carol@example.com"]
    assert p.cc_addrs == ["watch@example.com"]
    assert p.in_reply_to == "<earlier@example.com>"
    assert p.refs == ["<root@example.com>", "<earlier@example.com>"]


def test_attachment_is_extracted():
    p = parse_message(_eml.with_attachment())
    assert len(p.attachments) == 1
    a = p.attachments[0]
    assert a.filename == "pixel.png"
    assert a.mime_type == "image/png"
    assert a.payload.startswith(b"\x89PNG")
    assert p.body_text.strip() == "See attached."


def test_utf8_subject_is_decoded():
    p = parse_message(_eml.utf8_subject())
    assert p.subject == "Tést héllo"


def test_missing_message_id_returns_none_but_has_sha():
    p = parse_message(_eml.no_message_id())
    assert p.message_id is None
    assert len(p.raw_sha256) == 32


def test_headers_are_dict_of_lists_and_jsonable():
    import json

    p = parse_message(_eml.multipart_alt())
    assert isinstance(p.headers, dict)
    for v in p.headers.values():
        assert isinstance(v, list)
        for item in v:
            assert isinstance(item, str)
    # Must round-trip through JSON for JSONB insertion.
    json.dumps(p.headers)


def test_attachment_only_message_gets_synthesized_subject_and_body():
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Date"] = "Wed, 01 Jan 2025 12:00:00 +0000"
    msg["Message-Id"] = "<atts-only@example.com>"
    # No Subject, no body text — only attachments.
    msg.make_mixed()
    msg.add_attachment(
        b"pdfbytes", maintype="application", subtype="pdf", filename="invoice.pdf"
    )
    msg.add_attachment(
        b"imgbytes", maintype="image", subtype="jpeg", filename="receipt.jpg"
    )

    p = parse_message(msg.as_bytes())

    assert p.subject == "{attachments only}"
    assert p.body_text == "{attachments: invoice.pdf, receipt.jpg}"
    assert len(p.attachments) == 2  # real attachments still intact


def test_attachments_present_but_subject_already_set_is_not_overwritten():
    p = parse_message(_eml.with_attachment())  # has Subject: "Photo" + body "See attached."
    assert p.subject == "Photo"
    assert "See attached" in (p.body_text or "")


def test_no_attachments_means_no_synthesis():
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Date"] = "Wed, 01 Jan 2025 12:00:00 +0000"
    msg["Message-Id"] = "<empty@example.com>"
    # Deliberately empty: no subject, no body, no attachments.
    p = parse_message(msg.as_bytes())
    # subject/body stay None — Postgres TEXT accepts NULL just fine.
    assert p.subject is None
    assert p.body_text is None
    assert p.attachments == []


def test_nul_bytes_in_text_fields_are_stripped():
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "before\x00after"
    msg["Date"] = "Wed, 01 Jan 2025 12:00:00 +0000"
    msg["Message-Id"] = "<nul-1@example.com>"
    msg.set_content("body before\x00body after")
    raw = msg.as_bytes()

    p = parse_message(raw)
    # Postgres TEXT rejects NUL bytes; the parser is the right place to strip them.
    assert "\x00" not in (p.subject or "")
    assert p.subject == "beforeafter"
    assert "\x00" not in (p.body_text or "")
    assert "body before" in p.body_text and "body after" in p.body_text


def test_two_attachments_same_filename_both_captured():
    p = parse_message(_eml.two_attachments_same_name())
    assert [a.filename for a in p.attachments] == ["note.txt", "note.txt"]
    assert p.attachments[0].payload == b"file-one"
    assert p.attachments[1].payload == b"file-two"


def test_inline_image_content_id_is_captured():
    """Inline images carry a Content-Id header — the parser must preserve it
    (sans angle brackets) so HTML rendering can rewrite cid: references."""
    p = parse_message(_eml.html_with_inline_image())
    assert len(p.attachments) == 1
    att = p.attachments[0]
    assert att.content_id == "inline-pixel@example"
    assert att.mime_type == "image/png"
    assert att.payload.startswith(b"\x89PNG")


def test_non_inline_attachment_has_none_content_id():
    p = parse_message(_eml.with_attachment())
    assert len(p.attachments) == 1
    assert p.attachments[0].content_id is None


def test_text_part_with_unknown_charset_falls_back_to_utf8_replace():
    """A part declaring an unrecognised charset must not crash parsing.
    ``get_content()`` raises LookupError on the unknown codec; the parser
    falls back to a loose UTF-8 decode of the raw payload bytes."""
    raw = (
        b"From: alice@example.com\r\n"
        b"To: bob@example.com\r\n"
        b"Subject: Bad charset\r\n"
        b"Date: Wed, 01 Jan 2025 12:00:00 +0000\r\n"
        b"Message-Id: <badcharset@example.com>\r\n"
        b'Content-Type: text/plain; charset="x-no-such-charset"\r\n'
        b"Content-Transfer-Encoding: 8bit\r\n"
        b"\r\n"
        b"hello fallback body\r\n"
    )
    p = parse_message(raw)
    assert p.body_text is not None
    assert "hello fallback body" in p.body_text


def test_text_part_get_content_unicodeerror_uses_loose_fallback(monkeypatch):
    """The ``except UnicodeDecodeError`` arm of ``_decode_part_text`` must fall
    back to a loose UTF-8 decode of the raw payload, never propagate.

    ``get_content()`` decodes text with ``errors="replace"`` internally, so it
    cannot raise ``UnicodeDecodeError`` on a real text part — the arm is only
    reachable if a stricter codec path ever surfaces. Force it here so the
    fallback (``_decoded_payload`` + ``errors="replace"``) is pinned as a
    regression guard for the typed-helper refactor (PR #131)."""
    raw = (
        b"From: alice@example.com\r\n"
        b"To: bob@example.com\r\n"
        b"Subject: Bad bytes\r\n"
        b"Date: Wed, 01 Jan 2025 12:00:00 +0000\r\n"
        b"Message-Id: <badbytes@example.com>\r\n"
        b'Content-Type: text/plain; charset="utf-8"\r\n'
        b"Content-Transfer-Encoding: 8bit\r\n"
        b"\r\n"
        b"caf\xe9 body\r\n"  # 0xe9 is not valid standalone UTF-8
    )
    msg = email.message_from_bytes(raw, _class=EmailMessage, policy=email.policy.default)
    part = msg.get_body(preferencelist=("plain",))
    assert part is not None

    def _raise(*_a, **_k):
        raise UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "forced")

    monkeypatch.setattr(part, "get_content", _raise)

    out = _decode_part_text(part)
    assert out is not None
    assert "body" in out
    assert "�" in out  # the 0xe9 byte round-trips through errors="replace"


class TestNormalizeMessageId:
    """A degenerate Message-Id must collapse to None so the raw-SHA256 dedup
    fallback engages instead of merging two distinct messages (#222B)."""

    def test_well_formed_id_is_returned_unchanged(self):
        assert normalize_message_id("<abc@example.com>") == "<abc@example.com>"

    def test_absent_header_stays_none(self):
        assert normalize_message_id(None) is None

    @pytest.mark.parametrize(
        "value",
        [
            # `email.policy.default` already collapses a whitespace-only header
            # body to "", so the pre-fix `if message_id` guard caught these.
            "",
            "   ",
            "\t",
            # These are the forms that actually reached the DB as a truthy,
            # non-unique message_id and collapsed distinct messages.
            "<>",
            "< >",
            "<\t>",
            "  <>  ",
        ],
    )
    def test_degenerate_values_become_none(self, value):
        assert normalize_message_id(value) is None

    def test_surrounding_whitespace_is_stripped(self):
        """So '<a@b>' and ' <a@b> ' dedup as the same message."""
        assert normalize_message_id("  <a@b>  ") == "<a@b>"


@pytest.mark.parametrize(
    ("wire", "parsed"),
    [
        (b"In-Reply-To:\r\n <a@b>\r\n", "<a@b>"),
        (b"In-Reply-To: <a@b> \t\r\n", "<a@b>"),
        (b"In-Reply-To: <>\r\n", None),
        (b"In-Reply-To: \x00 <a@b>\r\n", "<a@b>"),
        (b"", None),
    ],
    ids=["folded before the value", "trailing space", "empty", "behind a NUL", "absent"],
)
def test_in_reply_to_is_read_as_the_message_id_it_names_is(wire, parsed):
    """Else a reply cannot be joined to what it answers (#504)."""
    assert parse_message(wire + b"Subject: x\r\n\r\nbody").in_reply_to == parsed


def test_a_message_id_behind_a_nul_is_stored_without_the_space_between():
    """NULs are dropped on storing. Dropped last, they left ` <a@b>`, which
    `repair-message-ids` would strip and the next copy would not match (#504)."""
    raw = b"Message-Id: \x00 <a@b>\r\nSubject: x\r\n\r\nbody"
    assert parse_message(raw).message_id == "<a@b>"


def test_blank_message_id_header_parses_as_none():
    p = parse_message(_eml.degenerate_message_id("first"))
    assert p.message_id is None
    assert p.raw_sha256 is not None


def test_two_blank_message_id_messages_have_distinct_sha256():
    """The dedup fallback can only keep them apart if the digests differ."""
    a = parse_message(_eml.degenerate_message_id("first"))
    b = parse_message(_eml.degenerate_message_id("second"))
    assert a.message_id is None and b.message_id is None
    assert a.raw_sha256 != b.raw_sha256


class _MessageIdParseRaises(email.policy.EmailPolicy):
    """A policy whose `Message-Id` parse raises, as older stdlibs really do.

    CPython's structured-header parser is **not total**. On 3.12.3 an empty
    angle-addr raises `IndexError` out of `get_obs_local_part`; other malformed
    forms raise `AttributeError`. 3.13 guards the empty case, so on a current
    interpreter no real input provokes it -- and a fixture-driven test would
    silently stop exercising the guard on exactly the stdlib that still needs
    it. Raising at the policy seam is where the stdlib itself fails, so the pin
    holds on every interpreter.
    """

    def header_fetch_parse(self, name, value):  # type: ignore[no-untyped-def]
        if name.lower() == "message-id":
            raise IndexError("list index out of range")
        return super().header_fetch_parse(name, value)


def test_an_unparsable_message_id_does_not_poison_the_message(monkeypatch):
    """An exception escaping the header read cost the whole message (#222B).

    `parse_message` is called under a per-message SAVEPOINT, so a raise here
    lands the mail in `failed_messages` -- permanently, since the same bytes
    re-parse the same way on every `retry-failed`. A header the parser cannot
    read carries no identity, so it must degrade to None and let the
    `raw_sha256` fallback dedup it.
    """
    monkeypatch.setattr(email.policy, "default", _MessageIdParseRaises())

    p = parse_message(_eml.degenerate_message_id("first"))

    assert p.message_id is None
    assert p.raw_sha256 is not None


def test_an_unparsable_header_keeps_its_raw_value_and_leaves_others_intact(monkeypatch):
    """Degrade only the offending header, never the whole `headers` column.

    The read happens twice -- `msg.get("Message-Id")` and `msg.items()` for the
    headers dict -- so guarding only the first leaves the message poisoned one
    line later.
    """
    monkeypatch.setattr(email.policy, "default", _MessageIdParseRaises())

    p = parse_message(_eml.degenerate_message_id("first"))

    assert p.headers["Message-Id"] == ["<>"]
    assert p.headers["From"] == ["alice@example.com"]


# --- #484: parts of a nested multipart/related ------------------------------


def _names(p) -> list[tuple[str, bool]]:
    return [(a.filename, a.nested) for a in p.attachments]


def test_an_image_in_a_nested_related_is_captured():
    """``alternative[text, related[html, logo]]``: the stdlib yields no
    attachment at all for it, so the reading pane had nothing to show."""
    p = parse_message(_eml.html_nested_related())
    assert _names(p) == [("logo.png", True)]
    att = p.attachments[0]
    assert (att.content_id, att.mime_type, att.payload) == (
        "logo@x", "image/png", _eml.NESTED_LOGO_BYTES)


def test_nested_parts_come_after_the_top_level_ones():
    """Stored entries are addressed by position
    (``/v1/messages/{id}/attachments/{index}``), and the backfill for old mail
    can only append. A new message must get the same order."""
    p = parse_message(_eml.html_nested_related(with_pdf=True))
    assert _names(p) == [("invoice.pdf", False), ("logo.png", True)]


def test_a_top_level_related_part_is_captured_once_and_is_not_nested():
    p = parse_message(_eml.html_related_logo_only())
    assert _names(p) == [("logo.png", False)]


def test_nested_parts_do_not_make_a_message_attachments_only():
    """The placeholder subject and body are for mail that is *only*
    attachments. An HTML mail with a logo has a body, and the backfill for
    old mail appends entries without touching ``subject``/``body_text`` — so
    the parser must not either, or the same mail would be stored differently
    depending on when it arrived."""
    raw = _eml.html_nested_related(with_text=False)
    msg = email.message_from_bytes(raw, _class=EmailMessage, policy=email.policy.default)
    del msg["Subject"]
    p = parse_message(msg.as_bytes())
    assert _names(p) == [("logo.png", True)]
    assert p.subject is None
    assert p.body_text is None
    assert "cid:logo@x" in (p.body_html or "")


@pytest.mark.parametrize("raw", [
    _eml.html_nested_related(),
    _eml.html_nested_related(with_pdf=True),
    _eml.html_nested_related(with_text=False),
    _eml.html_related_logo_only(),
    _eml.html_with_mixed_parts(),
    _eml.plain(),
])
def test_the_backfill_s_parse_agrees_with_the_full_one(raw):
    """``nested_backfill`` decides from this what a stored message lacks, so
    it must be ``parse_message``'s own list -- or nothing at all for a mail
    without a nested part, which is what lets a full pass skip decoding the
    top-level attachments of every other mail."""
    whole = parse_message(raw).attachments
    expected = whole if any(a.nested for a in whole) else []
    assert parse_attachments_if_nested(raw) == expected


@pytest.mark.parametrize("raw", [
    _eml.html_nested_related(),
    _eml.html_nested_related(with_pdf=True, logo_name=None),
    _eml.html_related_logo_only(),
    _eml.html_with_mixed_parts(),
    _eml.with_attachment(),
    _eml.plain(),
    b"r",
])
def test_parse_attachments_is_the_full_parse_s_list(raw):
    """``embedded_backfill`` reads each part's own MIME type off this (#487),
    so it must be the list the writer was handed, in the same order."""
    assert parse_attachments(raw) == parse_message(raw).attachments


def test_a_nested_part_whose_file_name_cannot_be_read_is_stored_nameless(monkeypatch):
    """The stdlib's header parser is not total (#314). Before #484 nothing
    read a nested part's headers, so such a mail was stored; failing it now
    would drop mail that arrives after the upgrade and keep the same mail if
    it arrived before. Raised at the seam: which inputs make the stdlib raise
    depends on the interpreter."""
    real = EmailMessage.get_filename

    def _unreadable(self, *args, **kwargs):
        if self.get_content_type() == "image/png":
            raise IndexError("string index out of range")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(EmailMessage, "get_filename", _unreadable)
    p = parse_message(_eml.html_nested_related(with_pdf=True))
    assert _names(p) == [("invoice.pdf", False), ("attachment", True)]
    assert p.attachments[1].payload == _eml.NESTED_LOGO_BYTES


def test_a_real_unreadable_content_disposition_does_not_fail_the_message():
    """``filename*`` with no value: ``IndexError`` out of ``get_filename()``
    on CPython 3.13.14. Whatever this interpreter makes of it, the mail
    parses and the image is stored."""
    raw = _eml.html_nested_related().replace(
        b'filename="logo.png"', b"filename*")
    assert b"filename*" in raw
    p = parse_message(raw)
    assert [a.payload for a in p.attachments] == [_eml.NESTED_LOGO_BYTES]
