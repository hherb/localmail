# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Unauthenticated /v1/version and /v1/health endpoints + /v1/capabilities."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request

from localmail import __version__ as SERVER_VERSION
from localmail import __version_source__ as VERSION_SOURCE
from localmail.api.errors import FeatureUnavailable
from localmail.build_report import resolve_build_info
from localmail.serve.middleware import get_authenticated_user

API_MAJOR = 1
# 1: GET /v1/messages/{id}?headers=list (#379). An older server answers an
# unknown mode with 200 and no headers key, so this is the only feature signal.
# 2: GET /v1/messages/{id}/attachments/{index}[/text], and offset/limit on
# both text routes. An older server answers the index route 404, which a
# client cannot tell from a missing message or index; and it ignores
# offset/limit, answering 200 with the whole text and no next_offset — the
# silent half, as with `headers=list` under 1.
# 3: `fields` and `snippet_chars` on POST /v1/search (kastellan slice E).
# A server at api_minor >= 1 refuses both with a 400 naming the unknown field
# (#364); one older than that has no unknown-field check and ignores them
# silently. Bumped anyway, so a client can feature-detect without provoking a
# refusal. HTTP only: the MCP `search` tool takes neither, so this counter
# over-promises there; an agent that trusts it is refused by name (#368).
# 4: web-search syntax in the search `query` — `OR`, `"phrase"`, `-word`
# (#419). An older server reads each as a required plain word — so `-word`
# *requires* the word — and answers 200, so this is the only way a client
# (kastellan's planner) can know it works. Unlike 3, the feature reaches MCP
# too (the syntax rides in `query`), though only HTTP can read this counter.
# 5: attachment file names on search (#426) — they match the query (an older
# server ranks a named file by its body words alone), and `fields` accepts
# `attachment_filename` and `attachments` (an older one refuses them with a
# 400). Paging past a pool grow no longer repeats page 1. HTTP only for
# `fields`, as with 3.
# 6: `filters.attachment_name` (a substring of any attachment's file name)
# and the `date_local` hit field (#426 items 4 and 5). An older server
# refuses both with a 400, but reads an `attachment_name:` in `query` as free
# text. The filter reaches MCP too, as `attachment_name`;
# `date_local` is HTTP only, as with 3.
# 7: keyword search reads attachment text (#475). A word, code or phrase
# found only in an attachment's extracted text matches on both sorts, and
# `-word` excludes on it; a date-sorted hit that matched through an
# attachment alone carries a snippet (and `matched_arms:
# ["attachment_chunks"]`), where every date-sorted hit used to have an empty
# one. The request and response shapes are unchanged, and an older server
# answers 200 without those matches, so this counter is the only way a
# client can know a keyword search covered attachments. Reaches MCP too.
# 8: an image shown inside the HTML body is no longer an attachment, unless
# it is photo-sized (`embedded_images.MAX_EMBEDDED_IMAGE_BYTES`) (#365):
# `has_attachment`, `has:attachment` and a hit's `has_attachments` skip it, and
# attachment entries carry `embedded`. An older server answers 200 and counts
# it, with no `embedded` key. The filter reaches MCP too, as does `embedded`
# in `get_message`.
# 9: `from_me` (#493). Every search hit, `/v1/messages` row and message
# detail says whether the sender's address is one of the caller's accounts',
# and `filters.from_me` (query operator `from_me:true|false`) keeps one side.
# It repeats the `From:` header and is not proof of who sent a message. An
# older server refuses the filter with a 400, reads `from_me:` in `query` as
# free text, and sends no such key. Reaches MCP too (`from_me` on `search`,
# the key in every tool's rows).
# 10: leaving mail out by a text filter (#498): `filters.not_from`, `not_to`,
# `not_subject`, `not_attachment_name` and `not_lang` (a string or a list), and
# `-from:` and the like in `query`. An older server refuses the filters with a
# 400, but reads `-from:alice` as free text that *requires* the word "alice",
# with a 200. Reaches MCP too, under the same names.
# 11: an account can list other addresses its owner sends from, and `from_me`
# counts them. `other_addresses` is on the admin account detail, create and
# patch bodies; an older server ignores it there with a 200.
API_MINOR = 11

logger = logging.getLogger("localmail.serve")

router = APIRouter()


@router.get("/health")
def health(request: Request) -> dict[str, str]:
    """Liveness + DB-reachability check for load balancers.

    Returns 503 (via FastAPI's response model) only when the DB is unreachable;
    a 200 means the server can both accept connections and round-trip a SELECT.
    """
    pool = request.app.state.pool
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    except Exception as exc:
        logger.warning("health check db ping failed: %s", exc)
        raise FeatureUnavailable("database unreachable") from exc
    return {"status": "ok"}


@router.get("/version")
def version() -> dict[str, object]:
    """Identity of this server: protocol, version, and which build it is.

    `build_source` and `version_source` are always present and never null;
    only `build_hash` is nullable. Without them, "installed from a wheel"
    (normal) and "git ran and failed" (notable) are the same `null` — the shape
    #291 removed from the version line, which #278 would have reintroduced one
    field over.

    The human diagnostic is deliberately absent: this route is unauthenticated
    and `__version_diagnostic__` embeds rendered exception text carrying errno
    values and filesystem paths (#303). Identifiers yes; paths no. The human
    line stays in the server's logs, where #295 put it.
    """
    build = resolve_build_info()
    return {
        "api_major": API_MAJOR,
        "api_minor": API_MINOR,
        "server_version": SERVER_VERSION,
        "build_hash": build.build_hash,
        "build_source": build.source.wire_name,
        "version_source": VERSION_SOURCE.wire_name,
    }


@router.get("/capabilities")
def capabilities(_user=Depends(get_authenticated_user)) -> dict[str, bool]:
    return {
        "search": True,
        "attachments": True,
        "attachment_text": True,
        "threading": False,
        "send": False,
    }
