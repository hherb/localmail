# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Which parts of a mail are images embedded in its HTML body (#365).

A part is *embedded* iff it is an image, the HTML body shows it through
``<img src="cid:...">``, and it is at most ``MAX_EMBEDDED_IMAGE_BYTES``. Such a
part (a logo, a signature image) is listed like any other stored part, but
does not make the message one "with attachments".

Neither of the obvious markers decides this. A ``Content-ID`` does not: on the
Mac 2,033 of 9,228 PDFs carry one and nothing refers to it. Nor does
``Content-Disposition``: in a sample, 2,449 images the body shows were sent as
``attachment`` or with no disposition at all.

Whatever is in doubt stays counted, because hiding a real file is the worse
mistake: a reference this does not recognise (a CSS ``url(cid:...)``, a
``background`` attribute), an unknown size, a part that neither its type nor
its file name says is an image, and of several parts sharing a Content-ID all
but the one the reading pane shows.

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
from pathlib import PurePosixPath
from typing import Any, NamedTuple

from localmail.api.sanitize import embedded_image_cids

_KEY = "embedded"

#: A larger image counts as an attachment even when the body shows it. A
#: choice, informed by the shown images on the DGX: of the 20 over 2 MB, 16
#: were JPEGs and 11 had a camera's file name, while between 300 KB and 1 MB
#: almost none did. Changing it needs a `backfill-embedded-attachments` run to
#: reach stored messages, and an edit where the user is told "1 MB": the MCP
#: `has_attachment` description, README, docs/mcp-usage.md and the manual.
MAX_EMBEDDED_IMAGE_BYTES = 1_000_000

#: Needed beside the MIME type: of 9,150 shown images on the DGX, 43 had an
#: image's file name under ``application/octet-stream`` or ``text/plain``.
_IMAGE_SUFFIXES = frozenset({
    ".bmp", ".gif", ".heic", ".jpeg", ".jpg", ".png", ".svg", ".tif", ".tiff",
    ".webp",
})


class Blob(NamedTuple):
    """What the rule needs to know about a stored part's bytes."""
    size: int
    mime_type: str | None


def is_embedded(entry: Any) -> bool:
    """Whether a stored ``messages.attachments`` entry is marked embedded.

    Only a JSON ``true`` counts, as in ``attachment_presence``."""
    return isinstance(entry, dict) and entry.get(_KEY) is True


def _content_id(entry: Any) -> str | None:
    """A stored entry's Content-ID without angle brackets (rows written by
    early versions have them), or ``None``."""
    cid = entry.get("content_id") if isinstance(entry, dict) else None
    return (cid.strip("<>") or None) if isinstance(cid, str) else None


def cid_map(entries: list[Any]) -> dict[str, str]:
    """``{Content-ID: sha256 hex}`` of the stored entries that have both: the
    part each ``cid:`` reference in the body leads to. If several share an id
    it is the last."""
    out: dict[str, str] = {}
    for entry in entries:
        cid = _content_id(entry)
        if cid is not None and isinstance(sha := entry.get("sha256"), str) and sha:
            out[cid] = sha
    return out


def _has_image_name(entry: dict[str, Any]) -> bool:
    name = entry.get("filename")
    return (isinstance(name, str)
            and PurePosixPath(name).suffix.lower() in _IMAGE_SUFFIXES)


def _has_image_type(blob: Blob) -> bool:
    return (blob.mime_type or "").lower().startswith("image/")


def shown_parts(
    entries: list[Any], body_html: str | None,
) -> frozenset[tuple[str, str]]:
    """The ``(Content-ID, sha256)`` of each stored part the HTML body shows
    through ``<img src="cid:...">``. This is the step that scans the HTML."""
    by_cid = cid_map(entries)
    if not (body_html and by_cid):
        return frozenset()
    return frozenset((cid, by_cid[cid])
                     for cid in embedded_image_cids(body_html) if cid in by_cid)


def _small_shown_blob(
    entry: dict[str, Any], shown: frozenset[tuple[str, str]],
    blobs: Mapping[str, Blob],
) -> Blob | None:
    """The entry's blob if the body shows the part and it is small enough to
    be embedded, else ``None``. What is left to ask is whether it is an
    image."""
    sha = entry.get("sha256")
    if not isinstance(sha, str) or (_content_id(entry), sha) not in shown:
        return None
    blob = blobs.get(sha.lower())
    if blob is None or blob.size > MAX_EMBEDDED_IMAGE_BYTES:
        return None
    return blob


def parts_resting_on_type(
    entries: list[Any], shown: frozenset[tuple[str, str]], *,
    blobs: Mapping[str, Blob],
) -> frozenset[str]:
    """The parts whose mark a MIME type decides, by sha256 in lower-case hex:
    the body shows the part, it is small enough, and its file name does not
    say it is an image. ``shown`` is ``shown_parts(entries, body_html)``.

    For a caller whose ``blobs`` may carry the wrong type. An
    ``attachment_blobs`` row keeps the type of whichever mail brought the
    bytes first, so ``embedded_backfill`` re-reads a mail for its parts' own
    types exactly when this is not empty (#487), and wants each of these
    parts from it. Where it is empty, no type in ``blobs`` changes what
    ``mark_shown`` returns, and for each part it names some type would:
    ``test_embedded_image_types.py`` pins both directions.
    """
    return frozenset(
        entry["sha256"].lower() for entry in entries
        if isinstance(entry, dict) and not _has_image_name(entry)
        and _small_shown_blob(entry, shown, blobs) is not None)


def mark_shown(
    entries: list[Any], shown: frozenset[tuple[str, str]], *,
    blobs: Mapping[str, Blob],
) -> list[Any]:
    """``entries`` with the mark set exactly on the embedded images, given
    what the body shows (``shown_parts``).

    ``blobs`` is keyed by ``sha256`` in lower-case hex; a part it does not
    name is of unknown size. Recomputes: a mark that no longer holds is
    dropped. Returns new entries in the same order; a malformed one passes
    through.
    """
    def _holds(entry: dict[str, Any]) -> bool:
        blob = _small_shown_blob(entry, shown, blobs)
        return blob is not None and (_has_image_type(blob) or _has_image_name(entry))

    def _marked(entry: Any) -> Any:
        if not isinstance(entry, dict):
            return entry
        bare = {k: v for k, v in entry.items() if k != _KEY}
        return {**bare, _KEY: True} if _holds(entry) else bare

    return [_marked(e) for e in entries]


def mark_embedded(
    entries: list[Any], body_html: str | None, *, blobs: Mapping[str, Blob],
) -> list[Any]:
    """``mark_shown`` over what ``body_html`` shows: the whole rule in one
    call, for a caller that has each part's own size and type."""
    return mark_shown(entries, shown_parts(entries, body_html), blobs=blobs)
