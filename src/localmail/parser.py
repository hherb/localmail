# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""RFC822 -> structured ParsedMessage (no side effects, no DB, no IO)."""

from __future__ import annotations

import email
import email.policy
import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage, MIMEPart
from email.utils import getaddresses
from typing import Any

from localmail.date_header import date_sent_instant
from localmail.header_block import entries_from_message, group_entries
from localmail.pgtext import strip_nuls, strip_nuls_all
from localmail.related_parts import nested_related_parts


@dataclass
class Attachment:
    filename: str
    mime_type: str
    payload: bytes
    # Content-ID header value with the angle brackets stripped (e.g.
    # "image1@example"), or None when the part has none. Any part may carry
    # one, so it does not mean "inline" (see `embedded_images`). Used
    # downstream to rewrite `<img src="cid:…">` to the actual blob URL.
    content_id: str | None = None
    # True for a part found beside the HTML body in a `multipart/related`
    # below the top level (#484, see `related_parts`). Such parts come last
    # in `ParsedMessage.attachments`, and `nested_backfill` appends exactly
    # these to a message stored before #484.
    nested: bool = False


@dataclass
class ParsedMessage:
    message_id: str | None
    raw_sha256: bytes
    in_reply_to: str | None
    refs: list[str]
    subject: str | None
    from_addr: str | None
    from_name: str | None
    to_addrs: list[str]
    cc_addrs: list[str]
    bcc_addrs: list[str]
    date_sent: datetime | None
    headers: dict[str, list[str]]
    body_text: str | None
    body_html: str | None
    raw_bytes: bytes
    size_bytes: int
    attachments: list[Attachment] = field(default_factory=list)


def _address_list(msg: EmailMessage, header: str) -> list[str]:
    raw = msg.get_all(header, [])
    if not raw:
        return []
    return [addr for _, addr in getaddresses(raw) if addr]


def _from_pair(msg: EmailMessage) -> tuple[str | None, str | None]:
    raw = msg.get_all("From", [])
    if not raw:
        return None, None
    pairs = getaddresses(raw)
    if not pairs:
        return None, None
    name, addr = pairs[0]
    return (addr or None), (name or None)


def _refs_list(msg: EmailMessage) -> list[str]:
    raw = msg.get("References")
    if not raw:
        return []
    return [tok for tok in str(raw).split() if tok]


def _date_sent(msg: EmailMessage) -> datetime | None:
    # Through the guard: a year overflowing a C long raises OverflowError out
    # of msg.get itself, which DateHeader.parse does not catch (#430).
    return date_sent_instant(_header_text(msg, "Date"))


def _header_text(msg: EmailMessage, name: str) -> str | None:
    """Read a structured header, treating one the stdlib cannot parse as absent.

    `email.policy.default` parses structured headers on *read*, and that parser
    is not total: CPython 3.12.3 raises `IndexError` out of
    `get_obs_local_part` for an empty angle-addr (`Message-Id: <>`), and other
    malformed forms raise `AttributeError`. 3.13 guards the empty case, so this
    is interpreter-dependent -- which is exactly why the guard belongs here
    rather than in a pinned Python version.

    Unguarded the exception escapes `parse_message`, and since that runs under
    a per-message SAVEPOINT the mail lands in `failed_messages` **permanently**:
    the same bytes re-parse the same way on every `retry-failed`.

    A header the parser cannot read carries no usable value, so it is reported
    absent -- for `Message-Id` that means `normalize_message_id`'s existing
    "no identity" path (`raw_sha256` dedup, #222B) engages, which is the same
    answer `<>` gets on an interpreter that can parse it.

    The catch is broad because the failure is: the stdlib raises `IndexError`,
    `AttributeError` and `HeaderParseError` for different malformed forms, and
    a narrower tuple would let the next form through as a poison pill.
    """
    try:
        value = msg.get(name)
    except Exception:
        return None
    return str(value) if value else None


def _headers_dict(msg: EmailMessage) -> dict[str, list[str]]:
    """Every header, grouped by wire spelling.

    The occurrences come from `header_block`, which `api.messages` also serves
    per occurrence — one rule, so the stored column and the wire agree on what
    a header's value *is*. Their contents can still differ: this column is a
    snapshot of whatever parser ran at sync time (11.6% of sampled live rows
    differ from a fresh parse by whitespace, #379), which is why the read path
    parses `raw_bytes` instead of serving it.
    """
    return group_entries(entries_from_message(msg))


def _decoded_payload(part: MIMEPart[Any, Any]) -> bytes:
    """Decoded payload bytes for a leaf part, or ``b""`` when absent.

    ``Message.get_payload(decode=True)`` is typed loosely (``bytes | Any``)
    even though a leaf part yields ``bytes | None`` at runtime; narrow it here
    so callers receive a concrete ``bytes`` instead of an unchecked union.
    """
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) else b""


def _decode_part_text(part: MIMEPart[Any, Any]) -> str | None:
    try:
        content = part.get_content()
    except (LookupError, UnicodeDecodeError):
        # Unknown charset or undecodable bytes: fall back to raw bytes decoded
        # loosely. errors="replace" guarantees this never raises.
        return _decoded_payload(part).decode("utf-8", errors="replace")
    if isinstance(content, bytes):
        return content.decode("utf-8", errors="replace")
    return content


def _html_part(msg: EmailMessage) -> MIMEPart[Any, Any] | None:
    """The part holding the HTML body, or ``None``."""
    part = msg.get_body(preferencelist=("html",))
    if part is not None and part.get_content_type() == "text/html":
        return part
    return None


def _bodies(
    msg: EmailMessage, html_part: MIMEPart[Any, Any] | None,
) -> tuple[str | None, str | None]:
    text: str | None = None

    text_part = msg.get_body(preferencelist=("plain",))
    if text_part is not None:
        text = _decode_part_text(text_part)

    html = _decode_part_text(html_part) if html_part is not None else None
    return text, html


def _content_id(part: MIMEPart[Any, Any]) -> str | None:
    raw = part.get("Content-Id")
    if not raw:
        return None
    cid = str(raw).strip()
    if cid.startswith("<") and cid.endswith(">"):
        cid = cid[1:-1]
    return strip_nuls(cid) or None


#: The subject stored for a mail that has attachments and no subject.
ATTACHMENTS_ONLY_SUBJECT = "{attachments only}"

#: The name of a part that has none of its own.
_NAMELESS = "attachment"


def _filename(part: MIMEPart[Any, Any]) -> str:
    """The part's file name, or ``_NAMELESS``.

    Also ``_NAMELESS`` when the stdlib cannot read the header that carries it
    (``Content-Disposition: inline; filename*`` raises ``IndexError`` on
    CPython 3.13). The part's bytes and Content-ID are still good, so only its
    name degrades -- the #314 rule, and the catch is broad for the reason
    ``_header_text``'s is. It matters most for nested parts (#484): nothing
    read their headers before, so a mail that used to be stored whole must
    not start failing over a logo's file name.
    """
    try:
        return part.get_filename() or _NAMELESS
    except Exception:
        return _NAMELESS


def _attachment(part: MIMEPart[Any, Any], *, nested: bool) -> Attachment:
    return Attachment(
        filename=_filename(part),
        mime_type=part.get_content_type(),
        payload=_decoded_payload(part),
        content_id=_content_id(part),
        nested=nested,
    )


def _attachments(msg: EmailMessage) -> list[Attachment]:
    """The top-level part's attachments, as the stdlib defines them."""
    return [_attachment(part, nested=False) for part in msg.iter_attachments()]


def _nested_attachments(
    msg: EmailMessage, html_part: MIMEPart[Any, Any] | None,
) -> list[Attachment]:
    """The parts beside the HTML body in a nested ``multipart/related``, which
    the stdlib does not count as attachments (#484)."""
    return [_attachment(part, nested=True)
            for part in nested_related_parts(msg, html_part)]


def normalize_message_id(value: str | None) -> str | None:
    """Collapse a degenerate `Message-Id` to None so raw-SHA dedup engages (#222B).

    Dedup falls back to `messages.raw_sha256` only when `message_id IS NULL`. A
    header that is present but blank -- `Message-Id:` with nothing but
    whitespace, or an empty angle-addr `<>` from a broken MTA -- is non-None and
    non-unique, so two distinct messages carrying it would collapse onto one row
    and the second message's body and attachments would be discarded.

    Surrounding whitespace is stripped so `<a@b>` and ` <a@b> ` are one message.
    Ordinary mail needs it: `email.policy.default` keeps trailing whitespace,
    and on CPython 3.12 also the space a folded value starts with (3.13 drops
    it). `In-Reply-To` goes through here too, so the two can be joined (#504).
    """
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    # An empty angle-addr carries no identity, only punctuation.
    if stripped.startswith("<") and stripped.endswith(">") and not stripped[1:-1].strip():
        return None
    return stripped


def _message(raw: bytes) -> EmailMessage:
    msg = email.message_from_bytes(raw, _class=EmailMessage, policy=email.policy.default)
    assert isinstance(msg, EmailMessage)
    return msg


def parse_attachments(raw: bytes) -> list[Attachment]:
    """``parse_message(raw).attachments``, without the rest of the parse.

    For ``embedded_backfill``, which needs each part's own MIME type (#487).
    """
    msg = _message(raw)
    return _attachments(msg) + _nested_attachments(msg, _html_part(msg))


def parse_attachments_if_nested(raw: bytes) -> list[Attachment]:
    """``parse_message(raw).attachments`` when any of them is ``nested``,
    else ``[]`` (#484).

    For ``nested_backfill``, which re-reads every stored mail to find the few
    with nested parts. For those it needs the top-level parts too (to tell
    which stored entries are theirs, and each part's own type); for the rest
    it needs nothing, so their top-level payloads are not decoded at all.
    """
    msg = _message(raw)
    nested = _nested_attachments(msg, _html_part(msg))
    return _attachments(msg) + nested if nested else []


def parse_message(raw: bytes) -> ParsedMessage:
    msg = _message(raw)

    from_addr, from_name = _from_pair(msg)
    html_part = _html_part(msg)
    text, html = _bodies(msg, html_part)

    # NULs first: one in front of the id would hide white space behind it.
    message_id = normalize_message_id(strip_nuls(_header_text(msg, "Message-Id")))

    # The same rule, so a reply can be joined to the message it answers (#504).
    in_reply_to = msg.get("In-Reply-To")
    in_reply_to = normalize_message_id(
        strip_nuls(str(in_reply_to)) if in_reply_to else None)

    subject = msg.get("Subject")
    subject = str(subject) if subject is not None else None

    headers = {k: strip_nuls_all(vs) for k, vs in _headers_dict(msg).items()}
    attachments = _attachments(msg)
    # Normalize "" -> None so empty subjects/bodies land as SQL NULL rather
    # than as an empty string the schema doesn't require.
    subject_clean = strip_nuls(subject) or None
    text_clean = strip_nuls(text) or None
    html_clean = strip_nuls(html) or None

    # Attachment-only messages (no subject, no text body) would otherwise be
    # invisible to FTS and to human browsers. Synthesize a placeholder so the
    # message has something to surface on — the original attachments are still
    # available verbatim via messages.attachments JSONB + the blobs tree.
    if attachments:
        if not subject_clean:
            subject_clean = ATTACHMENTS_ONLY_SUBJECT
        if not text_clean:
            names = [(strip_nuls(a.filename) or _NAMELESS) for a in attachments]
            text_clean = "{attachments: " + ", ".join(names) + "}"

    # After the placeholder, and after the top-level parts: a nested image
    # does not make a mail "attachments only", and `nested_backfill` can only
    # append to a stored message, so a new one must come out the same.
    attachments = attachments + _nested_attachments(msg, html_part)

    return ParsedMessage(
        message_id=message_id,
        raw_sha256=hashlib.sha256(raw).digest(),
        in_reply_to=in_reply_to,
        refs=strip_nuls_all(_refs_list(msg)),
        subject=subject_clean,
        from_addr=strip_nuls(from_addr),
        from_name=strip_nuls(from_name),
        to_addrs=strip_nuls_all(_address_list(msg, "To")),
        cc_addrs=strip_nuls_all(_address_list(msg, "Cc")),
        bcc_addrs=strip_nuls_all(_address_list(msg, "Bcc")),
        date_sent=_date_sent(msg),
        headers=headers,
        body_text=text_clean,
        body_html=html_clean,
        raw_bytes=raw,
        size_bytes=len(raw),
        attachments=attachments,
    )
