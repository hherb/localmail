# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The filters that take text, and leaving mail out by them (#498).

``from:alice`` keeps the mail this module's ``from`` predicate holds for;
``-from:alice`` keeps the rest. Both read the one predicate, so an exclusion
is the exact complement of its filter. (``account:`` resolves its names to
ids first; ``-account:`` compares the names. A test pins that they agree.)

The complement is ``IS NOT TRUE``, never ``NOT``: a comparison with a NULL
column is NULL, and so is its ``NOT``, so a message with no display name or no
subject would be in neither half and vanish from the answer with nothing said.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

from localmail.search.attachment_names import NAME_CONTAINS_SQL


class Exclusion(NamedTuple):
    """``-op:value``: leave out the mail ``op:value`` would return."""

    op: str
    value: str


def _literal(value: str) -> str:
    """``value`` as a LIKE pattern that matches only itself.

    Unescaped, ``-from:john_doe`` also hides ``johnXdoe``, which the answer
    does not show, and a trailing backslash is an error Postgres raises only
    on the rows that get that far (``label:INBO\\`` with an INBOX).
    """
    return re.sub(r"([\\%_])", r"\\\1", value)


def _contains(value: str) -> str:
    return f"%{_literal(value)}%"


#: ``mailboxes`` the message sits in, by name; the comparison follows.
_IN_A_MAILBOX_SQL = (
    "EXISTS (SELECT 1 FROM message_labels ml JOIN mailboxes mb ON mb.id = ml.mailbox_id"
    " WHERE ml.message_id = m.id AND mb.name {comparison})"
)

FROM_SQL = "(m.from_addr ILIKE %s OR m.from_name ILIKE %s)"
TO_SQL = "EXISTS (SELECT 1 FROM unnest(m.to_addrs) t WHERE t ILIKE %s)"
SUBJECT_SQL = "m.subject ILIKE %s"
LABEL_SQL = _IN_A_MAILBOX_SQL.format(comparison="ILIKE %s")
#: Exact names, any of the list.
FOLDERS_SQL = _IN_A_MAILBOX_SQL.format(comparison="= ANY(%s)")
#: ``messages.body_lang`` is populated per message by language detection
#: (migration 0015). The leading ``IS NOT NULL`` matches the partial index
#: predicate, so the planner uses ``messages_body_lang_idx`` even on tables
#: where the column is sparsely populated.
LANGUAGES_SQL = "m.body_lang IS NOT NULL AND m.body_lang = ANY(%s)"
#: By name rather than by a resolved id: a name no account has then excludes
#: nothing by itself, with no empty-list case to get wrong.
_ACCOUNT_SQL = "m.account_id IN (SELECT a.id FROM accounts a WHERE a.name = %s)"

#: Per operator: its predicate on ``m`` and the parameters one value makes.
#: The substring operators are an agent-facing contract; see ``_filter_sql``.
_PREDICATES: dict[str, tuple[str, Callable[[str], list[Any]]]] = {
    "from": (FROM_SQL, lambda v: [_contains(v)] * 2),
    "to": (TO_SQL, lambda v: [_contains(v)]),
    "subject": (SUBJECT_SQL, lambda v: [_contains(v)]),
    "attachment_name": (NAME_CONTAINS_SQL, lambda v: [v]),
    "label": (LABEL_SQL, lambda v: [_literal(v)]),
    "folder": (FOLDERS_SQL, lambda v: [[v]]),
    "lang": (LANGUAGES_SQL, lambda v: [[v]]),
    "account": (_ACCOUNT_SQL, lambda v: [v]),
}

#: The operators ``-op:value`` excludes by. The rest are refused when negated
#: (``query._FIXED_SHAPE_OPERATORS``, #496).
EXCLUDABLE_OPERATORS = frozenset(_PREDICATES)

#: For the operators that compare a whole name: which of a list of names
#: nothing is called. Such an exclusion leaves the answer whole.
UNKNOWN_NAMES_SQL: dict[str, str] = {
    op: f"SELECT v FROM unnest(%s::text[]) v WHERE NOT EXISTS ({known})"
    for op, known in {
        "account": "SELECT 1 FROM accounts WHERE name = v",
        "folder": "SELECT 1 FROM mailboxes WHERE name = v",
        "label": "SELECT 1 FROM mailboxes WHERE lower(name) = lower(v)",
    }.items()
}

#: Exclusions one query may hold. Each adds a predicate and its parameters to
#: every retrieval statement, and Postgres refuses a statement with more than
#: 65,535 of those; far below that, each is a comparison per candidate row.
MAX_EXCLUSIONS = 100


def predicate_sql(op: str, value: str) -> tuple[str, list[Any]]:
    """What ``op:value`` holds for, as SQL on ``m``, with its parameters."""
    sql, params = _PREDICATES[op]
    return sql, params(value)


def exclusion_sql(exclusions: Sequence[Exclusion]) -> tuple[list[str], list[Any]]:
    """One clause per exclusion, all of which must hold, and the parameters."""
    clauses: list[str] = []
    params: list[Any] = []
    for op, value in exclusions:
        sql, values = predicate_sql(op, value)
        clauses.append(f"({sql}) IS NOT TRUE")
        params.extend(values)
    return clauses, params
