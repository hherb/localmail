# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Whether two mails under one Message-Id are the same message (#503).

Pure. A Message-Id is meant to be unique and is not: a newsletter reuses one
for every issue, a delivery notice carries the ID of the mail it reports on.
Storing one row per ID lost the second mail. Operator ruling on #503: losing
mail is not acceptable, so both are kept.

**Two mails are one message only when everything a reader sees is equal**:
sender, recipients, subject, date and body. What is left to differ is what
delivery adds or changes in the header block (``Received``, ``DKIM-Signature``,
``List-…``), and only that is lost when a copy is folded into the stored row.

**In doubt the answer is "different".** A mailing list that adds a footer or a
relay that re-encodes the body makes a second row for one message. That is
visible and harmless; the opposite mistake loses mail without a trace.

The body is compared as bytes, not as parsed parts: the parser reports an
attached mail as an empty part (#485), so two mails that differ only in what
is attached would look equal. It is also cheap on a mail built to be slow to
parse.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, fields

from .header_block import header_block_of_whole
from .parser import parse_message

#: What transport may change in a body without changing the message: line
#: endings, folding, blank lines at the end.
_WHITE_SPACE = b" \t\r\n"


def _squeezed(text: str | None) -> str:
    """Without any white space: folding moves it, so it says nothing."""
    return "".join((text or "").split())


def _addresses(values: list[str]) -> tuple[str, ...]:
    return tuple(sorted(_squeezed(v).casefold() for v in values))


def date_text(headers: dict[str, list[str]]) -> str:
    """The ``Date`` header as text, "" without one.

    As text, so two dates no parser understands still count as different.
    ``headers`` is ``ParsedMessage.headers``, keyed by the wire's spelling.
    """
    return _squeezed("".join(
        value for name, values in headers.items() if name.casefold() == "date"
        for value in values))


@dataclass(frozen=True)
class MessageContent:
    """What makes a mail that mail. Compare with ``content_differences``."""

    sender: str
    to: tuple[str, ...]
    cc: tuple[str, ...]
    bcc: tuple[str, ...]
    subject: str
    date: str
    body: bytes


def message_content(raw: bytes) -> MessageContent:
    """The identity of the mail in ``raw``.

    Always computed from the raw bytes, also for a stored mail: a stored
    column holds what the parser of its day made of them.
    """
    header = header_block_of_whole(raw)
    parsed = parse_message(header)
    body = raw[len(header):].translate(None, _WHITE_SPACE)
    return MessageContent(
        sender=_squeezed(parsed.from_addr).casefold(),
        to=_addresses(parsed.to_addrs),
        cc=_addresses(parsed.cc_addrs),
        bcc=_addresses(parsed.bcc_addrs),
        subject=_squeezed(parsed.subject),
        date=date_text(parsed.headers),
        body=hashlib.sha256(body).digest(),
    )


def content_differences(a: MessageContent, b: MessageContent) -> tuple[str, ...]:
    """The names of the fields that differ; empty for the same message."""
    return tuple(f.name for f in fields(MessageContent)
                 if getattr(a, f.name) != getattr(b, f.name))
