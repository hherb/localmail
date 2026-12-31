# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Whether two mails that share a Message-Id are different messages (#503).

Pure. Sync stores one row per Message-Id and account, which is right for the
usual case: one message under several labels, or the Sent copy and the copy
that came back through a mailing list. Those copies often differ byte for
byte, so comparing the raw bytes proves nothing. What a relay rarely changes
is who wrote the mail and what it is called.

The rule is a hint for a log line, not a dedup key. It is wrong both ways: a
list that rewrites the sender or puts its name into the subject makes one
message look like two, and two mails with one sender and one subject look
like one.

Both fields count. A live archive of 39,444 mails held two such pairs, and
both had the *same* sender: a newsletter that reuses its Message-Id.
"""

from __future__ import annotations

from .parser import ATTACHMENTS_ONLY_SUBJECT

#: The names a report uses for what differs.
SENDER = "sender"
SUBJECT = "subject"


def _sender_key(sender: str | None) -> str:
    return (sender or "").strip().casefold()


def _subject_key(subject: str | None) -> str:
    """Without any white space: rows stored by an older parser hold the same
    subject folded differently, so its position and amount say nothing.

    The parser's placeholder counts as no subject: a list footer is an
    attachment to the parser, so only the returned copy may carry it."""
    if subject == ATTACHMENTS_ONLY_SUBJECT:
        return ""
    return "".join((subject or "").split()).casefold()


def collision_differences(
    *,
    stored_sender: str | None,
    stored_subject: str | None,
    sender: str | None,
    subject: str | None,
) -> tuple[str, ...]:
    """What tells the two mails apart: ``SENDER``, ``SUBJECT``, both or none.

    Empty means "a copy of the same message, as far as these two fields show".
    """
    differences = []
    if _sender_key(stored_sender) != _sender_key(sender):
        differences.append(SENDER)
    if _subject_key(stored_subject) != _subject_key(subject):
        differences.append(SUBJECT)
    return tuple(differences)
