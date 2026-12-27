# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The parts beside the HTML body in a nested ``multipart/related`` (#484).

The stdlib's ``iter_attachments()`` yields the top-level part's direct
children only. So of the usual shapes of a mail with a logo it finds the
image in one::

    related[html, image]                              the image
    alternative[text, related[html, image]]           nothing
    mixed[alternative[text, related[html, image]], pdf]   the PDF only

and the reading pane had nothing to show for a ``cid:`` reference into the
other two. On the DGX 2,767 of the 5,297 messages whose body names a ``cid:``
image were missing at least one.

``nested_related_parts`` returns what the stdlib leaves out: for every
``multipart/related`` between the top level and the HTML body, each part
except its root. That is the set RFC 2387 lets the body refer to. The top
level itself is skipped, because ``iter_attachments()`` already yields its
parts and returning them here would store each twice. Pure.
"""
from __future__ import annotations

from email.message import MIMEPart
from typing import Any


def _is_container(part: MIMEPart[Any, Any]) -> bool:
    """A ``multipart/*`` with parts. Not ``message/rfc822``: an attached mail
    is a part of this one, and its own parts are not."""
    return part.get_content_maintype() == "multipart" and part.is_multipart()


def _ancestors(
    root: MIMEPart[Any, Any], target: MIMEPart[Any, Any],
) -> list[MIMEPart[Any, Any]]:
    """The containers holding ``target``, innermost first, up to and including
    ``root``; empty when ``target`` is ``root`` or is not under it.

    Iterative: it enters branches the stdlib's body search does not (the
    parts of a ``related`` ahead of the one ``start`` names), so the
    interpreter's recursion limit must not bound it.
    """
    parent: dict[int, MIMEPart[Any, Any]] = {}
    stack = [root]
    while stack:
        part = stack.pop()
        if part is target:
            break
        if _is_container(part):
            for child in part.iter_parts():
                parent[id(child)] = part
                stack.append(child)
    # A target that was never reached has no recorded parent, so the climb
    # below ends at once.
    out: list[MIMEPart[Any, Any]] = []
    node = target
    while id(node) in parent:
        node = parent[id(node)]
        out.append(node)
    return out


def nested_related_parts(
    msg: MIMEPart[Any, Any], body: MIMEPart[Any, Any] | None,
) -> list[MIMEPart[Any, Any]]:
    """The leaf parts beside ``body`` in each ``multipart/related`` that holds
    it below ``msg``'s top level, innermost container first.

    ``body`` is the part ``msg.get_body(("html",))`` returned, or ``None``.
    Which part of a ``related`` is its root is the stdlib's call
    (``iter_attachments()`` on that container, which honours ``start``). A
    part that is itself a multipart has no bytes of its own and is left out.
    """
    if body is None:
        return []
    out: list[MIMEPart[Any, Any]] = []
    for container in _ancestors(msg, body):
        if container is msg or container.get_content_subtype() != "related":
            continue
        out.extend(p for p in container.iter_attachments() if not p.is_multipart())
    return out
