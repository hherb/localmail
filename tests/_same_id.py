# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Mails that share a Message-Id, for the #503 tests."""

from __future__ import annotations

from email.message import EmailMessage

SHARED_ID = "<shared@example.com>"
DATE = "Wed, 01 Jan 2025 12:00:00 +0000"
LATER = "Sat, 01 Feb 2025 12:00:00 +0000"


def mail(
    *, sender: str = "Alice <alice@example.com>", to: str = "bob@example.com",
    cc: str | None = None, bcc: str | None = None, subject: str | None = "Hello",
    date: str | None = DATE, body: str = "body", message_id: str | None = SHARED_ID,
    received: str | None = None, attached: EmailMessage | None = None,
) -> bytes:
    msg = EmailMessage()
    for name, value in (("Received", received), ("From", sender), ("To", to),
                        ("Cc", cc), ("Bcc", bcc), ("Subject", subject),
                        ("Date", date), ("Message-Id", message_id)):
        if value is not None:
            msg[name] = value
    msg.set_content(body)
    if attached is not None:
        msg.add_attachment(attached)
        msg.set_boundary("fixed-boundary")
    return msg.as_bytes()


def attached_mail(text: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = "attached"
    msg.set_content(text)
    return msg
