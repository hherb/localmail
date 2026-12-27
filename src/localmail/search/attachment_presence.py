# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The one rule for "this message has attachments" (#364).

Three consumers compose it: the ``has_attachment`` filter in
``arms._filter_sql``, the hybrid path's hydration SELECT in
``Searcher._hydrate``, and the date walk's ``date_keyset.ROW_SQL_TEMPLATE``.
Before #364 the hit flag had its own rule ("the matched chunk was an
attachment's"), so a filtered search returned hits flagged ``false``.

An image embedded in the HTML body is not an attachment (#365). Which parts
those are is decided in Python when a message is stored
(``embedded_images.mark_embedded``); the SQL here only reads the mark. An
entry without one counts, so a row the backfill has not visited over-counts
as it always did.

It has its own module because ``arms`` imports ``searcher`` and ``searcher``
imports ``date_keyset`` at module level, so ``date_keyset`` taking this from
``arms`` would close an import cycle.
"""
from __future__ import annotations

#: True iff the ``messages.attachments`` element ``e.att`` is marked as an
#: embedded image. Never NULL. Only a JSON ``true`` counts, as in
#: ``embedded_images.is_embedded``.
EMBEDDED_ENTRY_SQL = "((e.att -> 'embedded') IS NOT DISTINCT FROM 'true'::jsonb)"

#: True iff ``m.attachments`` is an array with an entry that is not an
#: embedded image. Never NULL, so ``NOT`` of it is an exact complement.
#:
#: Guarded because ``jsonb_array_elements`` raises 22023 on a non-array, and
#: ``messages.attachments`` is ``JSONB NOT NULL DEFAULT '[]'`` with no CHECK.
#: Unguarded, one such row fails every search that evaluates the expression
#: on it — the filter in a WHERE clause whether or not the row is returned.
#: The price is that a malformed row reads as "no attachments", so
#: ``has_attachment=false`` admits it; no writer produces one, and the #280
#: guard in ``extract_queue`` makes the same call. A
#: ``CASE`` rather than ``AND``, because Postgres does not promise the order
#: in which ``AND``'s operands are evaluated. Contains no ``{}`` or ``%``, so
#: it composes safely into ``str.format`` templates and psycopg statements.
#:
#: The expansion is cheap: over a 40k-message archive it took a full scan
#: from 3 to 12 ms and a date-ordered page from 0.07 to 0.5 ms.
HAS_ATTACHMENT_SQL = (
    "(CASE WHEN jsonb_typeof(m.attachments) = 'array'"
    " THEN EXISTS (SELECT 1 FROM jsonb_array_elements(m.attachments) AS e(att)"
    f" WHERE NOT {EMBEDDED_ENTRY_SQL}) ELSE FALSE END)"
)
