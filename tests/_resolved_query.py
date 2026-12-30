# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""A parsed query as ``Searcher.search`` caches it (#493).

``search`` records whose addresses are "me" on the query before any hit is
built, and ``grow_pool`` reads them back off the cached pool. A test that puts
a pool in the cache by hand has to hand it such a query, or ``grow_pool``
raises, as it would for a production writer that forgot to resolve them.
"""
from __future__ import annotations

from dataclasses import replace

from localmail.search.query import ParsedQuery


def resolved(parsed: ParsedQuery, my_addresses: tuple[str, ...] = ()) -> ParsedQuery:
    """``parsed`` with ``my_addresses`` resolved (to nobody, by default)."""
    return replace(parsed, filters=replace(parsed.filters, my_addresses=my_addresses))
