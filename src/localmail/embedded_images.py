# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Which parts of a mail are images embedded in its HTML body (#365).

A part is *embedded* iff the HTML body shows it through
``<img src="cid:...">`` and it is at most ``MAX_EMBEDDED_IMAGE_BYTES``. Such a part (a logo, a signature image) is stored and
listed like any other, but does not make the message one "with attachments".

Neither of the obvious markers decides this. A ``Content-ID`` does not: on the
Mac 2,033 of 9,228 PDFs carry one and nothing refers to it. Nor does
``Content-Disposition``: in a sample, 2,449 images the body shows were sent as
``attachment`` or with no disposition at all.

A reference this does not recognise (a CSS ``url(cid:...)``, a ``background``
attribute) leaves the part counted, and so does an unknown size. Hiding a
real file is the worse mistake.

The size limit is there for photos: a mail app may place one in the body, and
it is still something the sender sent.

Recorded on the entry when the message is stored (``"embedded": true``,
omitted otherwise), so the SQL half (``search.attachment_presence``) reads a
flag and does not restate the rule. An entry without the key counts as an
attachment, so rows stored before #365 behave as they did until
``localmail backfill-embedded-attachments`` visits them. Pure.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from localmail.api.sanitize import embedded_image_cids

_KEY = "embedded"

#: A larger image counts as an attachment even when the body shows it. Set
#: from the shown images on the DGX: of the 20 over 2 MB, 16 were JPEGs and 11
#: had a camera's file name, while between 300 KB and 1 MB almost none did.
#: Changing it needs a `backfill-embedded-attachments` run to reach stored
#: messages.
MAX_EMBEDDED_IMAGE_BYTES = 1_000_000


def is_embedded(entry: Any) -> bool:
    """Whether a stored ``messages.attachments`` entry is marked embedded.

    Only a JSON ``true`` counts, as in ``attachment_presence``."""
    return isinstance(entry, dict) and entry.get(_KEY) is True


def content_id(entry: Any) -> str | None:
    """A stored entry's Content-ID without angle brackets (rows written by
    early versions have them), or ``None``."""
    cid = entry.get("content_id") if isinstance(entry, dict) else None
    return (cid.strip("<>") or None) if isinstance(cid, str) else None


def mark_embedded(
    entries: list[Any], body_html: str | None, *, sizes: Mapping[str, int],
) -> list[Any]:
    """``entries`` with the mark set exactly on the embedded images.

    ``sizes`` maps an entry's ``sha256`` (hex) to its decoded length; one it
    does not name is of unknown size. Recomputes: a mark that no longer holds is dropped. Returns new entries
    in the same order; a malformed one passes through.
    """
    shown: frozenset[str] = frozenset()
    if body_html and any(content_id(e) for e in entries):
        shown = embedded_image_cids(body_html)

    def _small_enough(entry: dict[str, Any]) -> bool:
        sha = entry.get("sha256")
        size = sizes.get(sha) if isinstance(sha, str) else None
        return size is not None and size <= MAX_EMBEDDED_IMAGE_BYTES

    def _marked(entry: Any) -> Any:
        if not isinstance(entry, dict):
            return entry
        bare = {k: v for k, v in entry.items() if k != _KEY}
        if content_id(entry) in shown and _small_enough(entry):
            return {**bare, _KEY: True}
        return bare

    return [_marked(e) for e in entries]
