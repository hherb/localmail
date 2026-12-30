# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Compact search hits: the `fields` projection (slice E).

Pure — no IO. The one authority for which hit keys a caller may name. The
rule returns a message or ``None`` (the
``account_names.account_name_error`` shape); the caller decides what an
error *is* (``run_search`` raises ``ValidationFailed``, a 400).

The sibling argument, ``snippet_chars``, is **not** ruled on here: its type
and floor are identical for a library caller, so they live in
``search.snippet_width`` and this boundary supplies only the cap (#390).

Spec: docs/superpowers/specs/2026-09-19-search-hit-projection-design.md
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

#: Names emitted only when a caller names them, so the default response
#: stays byte-identical. ``snippet`` is the honest, plain-text name for
#: ``snippet_html``, which has never held HTML. ``attachment_filename`` is the
#: file whose text matched (``None`` unless the best chunk was an
#: attachment's), and ``attachments`` lists every attachment the message
#: carries, in the ``GET /v1/messages/{id}`` entry shape (#426).
#: ``date_local`` is the ``Date:`` header's instant on the sender's own
#: clock (``None`` without a parseable one, or for ``-0000``); ``date`` is in
#: the server's session zone and may be the arrival time instead (#426).
OPT_IN_FIELDS: tuple[str, ...] = (
    "snippet", "attachment_filename", "attachments", "date_local")

#: Every name a `fields` projection may ask for, in the order the projected
#: hit's keys come back: exactly the keys ``api.search._to_api_result``
#: emits (pinned by a test, so a hit key added later cannot go missing
#: here), then ``OPT_IN_FIELDS``.
HIT_FIELDS: tuple[str, ...] = (
    "message_id", "account", "folder", "subject", "from", "to", "date",
    "snippet_html", "has_attachments", "from_me", "score", "matched_arms",
) + OPT_IN_FIELDS

_SNIPPET_ALIAS_OF = "snippet_html"

_KNOWN = frozenset(HIT_FIELDS)

#: The longest ``fields`` list accepted (#394). Duplicates are accepted, so
#: without a cap the caller chooses ``len(fields)``, and ``project_hit``'s
#: per-hit re-check costs that times every hit on the page. Set at four
#: times the 12 hit fields there were then (15 since #426, and the cap
#: deliberately did not move); it admits any honest call, repeats included,
#: by a wide margin. A literal rather than ``4 * len(HIT_FIELDS)`` so adding
#: a hit field does not silently move a documented wire limit.
MAX_FIELDS = 48


def fields_error(fields: object) -> str | None:
    """Why ``fields`` cannot be honoured, or ``None`` when it can.

    Refused: a non-list, an empty list (hits with no keys is a caller bug,
    not a request), a list longer than ``MAX_FIELDS``, a non-string element,
    and any name outside ``HIT_FIELDS`` — all of them named, so the caller
    can fix the call. Duplicates are accepted: the projection is a mapping,
    so they collapse without losing anything.

    The length is judged before any element is read, so the gate's own cost
    is bounded by the cap too.
    """
    if not isinstance(fields, list):
        return "fields must be a list of hit field names"
    if not fields:
        return ("fields must not be empty; omit it for the full hit, or name "
                f"at least one of: {', '.join(HIT_FIELDS)}")
    if len(fields) > MAX_FIELDS:
        return (f"fields has {len(fields)} entries; at most {MAX_FIELDS} "
                f"are accepted ({len(HIT_FIELDS)} hit fields exist)")
    if any(not isinstance(name, str) for name in fields):
        return "fields must contain only strings"
    unknown = sorted({name for name in fields if name not in _KNOWN})
    if not unknown:
        return None
    noun = "field" if len(unknown) == 1 else "fields"
    return (f"unknown hit {noun} {', '.join(repr(n) for n in unknown)}; "
            f"supported: {', '.join(HIT_FIELDS)}")


def project_hit(hit: dict[str, Any], fields: Sequence[str]) -> dict[str, Any]:
    """Return a new hit carrying exactly ``fields``, in ``HIT_FIELDS`` order.

    ``hit`` must carry every named opt-in field except ``snippet`` (derived
    here from ``snippet_html``); the caller resolves them, since
    ``attachments`` costs a query only worth running when it is named.

    ``fields`` must already have passed ``fields_error``, and that
    precondition is re-checked here rather than restated: an unvalidated
    ``fields`` raises ``ValueError`` rather than being honoured — a loud bug
    at the one boundary that can still see it. ``hit`` is not mutated.

    The check *delegates* (#392). The hand-written guard it replaced
    re-derived a subset of ``fields_error``'s judgement — names outside
    ``HIT_FIELDS``, and nothing else — so an **empty** list, the one shape
    ``fields_error`` calls a caller bug rather than a request, passed
    through and returned a hit with no keys at all. ``run_search`` gates
    ~250 lines before the call, with nothing between them carrying the fact
    of validation, which is why the precondition is written down; the
    enforcement has to be the rule itself, not a paraphrase of it.

    ``fields`` is materialised **once**, into ``names``, and both the check
    and the projection read that binding. Traversing the parameter twice
    drains a one-shot iterable on the first pass, so the second sees nothing
    and the comprehension returns a hit with no keys — silently, and
    verbatim the outcome the delegation above exists to end. The guard this
    replaced read ``set(fields)`` first and iterated *that*, so it was
    single-traversal by accident; the delegation has to be so on purpose.

    Cost is O(``len(fields)``) per hit, and ``len(fields)`` is at most
    ``MAX_FIELDS``: ``fields_error`` refuses a longer list (#394), and
    membership is a ``frozenset`` lookup. Before the cap the caller chose
    the bound — 20,000 names cost 212 ms on 200 hits.
    """
    names = list(fields)
    if (error := fields_error(names)) is not None:
        raise ValueError(error)
    source = {**hit, "snippet": hit[_SNIPPET_ALIAS_OF]}
    wanted = set(names)
    return {name: source[name] for name in HIT_FIELDS if name in wanted}
