# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Which parts of a mail are images embedded in its HTML body (#365).

A part is *embedded* iff the HTML body shows it through
``<img src="cid:...">``. Such a part (a logo, a signature image) is stored and
listed like any other, but does not make the message one "with attachments".

Neither of the obvious markers decides this. A ``Content-ID`` does not: on the
Mac 2,033 of 9,228 PDFs carry one and nothing refers to it. Nor does
``Content-Disposition``: in a sample, 2,449 images the body shows were sent as
``attachment`` or with no disposition at all.

A reference this does not recognise (a CSS ``url(cid:...)``, a ``background``
attribute) leaves the part counted. Hiding a real file is the worse mistake.

Recorded on the entry when the message is stored (``"embedded": true``,
omitted otherwise), so the SQL half (``search.attachment_presence``) reads a
flag and does not restate the rule. An entry without the key counts as an
attachment, so rows stored before #365 behave as they did until
``localmail backfill-embedded-attachments`` visits them. Pure.
"""
from __future__ import annotations

from typing import Any

from localmail.api.sanitize import embedded_image_cids

_KEY = "embedded"


def is_embedded(entry: Any) -> bool:
    """Whether a stored ``messages.attachments`` entry is marked embedded.

    Only a JSON ``true`` counts, as in ``attachment_presence``."""
    return isinstance(entry, dict) and entry.get(_KEY) is True


def content_id(entry: Any) -> str | None:
    """A stored entry's Content-ID without angle brackets (rows written by
    early versions have them), or ``None``."""
    cid = entry.get("content_id") if isinstance(entry, dict) else None
    return (cid.strip("<>") or None) if isinstance(cid, str) else None


def mark_embedded(entries: list[Any], body_html: str | None) -> list[Any]:
    """``entries`` with the mark set exactly on those ``body_html`` shows.

    Recomputes: a mark that no longer holds is dropped. Returns new entries
    in the same order; a malformed one passes through.
    """
    shown: frozenset[str] = frozenset()
    if body_html and any(content_id(e) for e in entries):
        shown = embedded_image_cids(body_html)

    def _marked(entry: Any) -> Any:
        if not isinstance(entry, dict):
            return entry
        bare = {k: v for k, v in entry.items() if k != _KEY}
        return {**bare, _KEY: True} if content_id(entry) in shown else bare

    return [_marked(e) for e in entries]
