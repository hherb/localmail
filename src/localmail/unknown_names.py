# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Word the refusal of a name the server does not know.

Pure. Shared by the ``/v1/search`` filters (#364) and the MCP tools (#368), so
that one slip reads the same on both transports.
"""
from __future__ import annotations

import difflib
from collections.abc import Collection, Iterable

#: How alike two names must be (``difflib``'s ratio) for one to be suggested.
#: High enough that ``from`` is not taken for ``from_me``.
SUGGESTION_CUTOFF = 0.8

#: How many unknown names one message spells out. The caller chooses how many
#: it sends, and each costs a ``difflib`` pass and a place in the answer.
MAX_NAMED = 10


def unknown_names_error(
    names: Iterable[str], *, supported: Collection[str], noun: str,
) -> str | None:
    """Name everything in ``names`` that is not ``supported``, or ``None``.

    The first `MAX_NAMED` unknown names are listed, each with the supported one
    it is close to if there is one, then a count of the rest, then everything
    supported. ``noun`` is the singular ("key", "argument").
    """
    unknown = sorted(n for n in names if n not in supported)
    if not unknown:
        return None
    known = sorted(supported)
    described = []
    for name in unknown[:MAX_NAMED]:
        close = difflib.get_close_matches(name, known, n=1, cutoff=SUGGESTION_CUTOFF)
        described.append(f"{name!r} (did you mean {close[0]!r}?)" if close else repr(name))
    if len(unknown) > MAX_NAMED:
        described.append(f"and {len(unknown) - MAX_NAMED} more")
    plural = "" if len(unknown) == 1 else "s"
    return (f"unknown {noun}{plural} {', '.join(described)}; "
            f"supported: {', '.join(known) or 'none'}")
