# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The one rule for "the user sent this message" (#493).

A message is *from me* when its sender address equals the address of one of
the caller's accounts, compared without regard to case and surrounding white
space. It repeats the ``From:`` header and proves nothing: a message that
claims one of those addresses as its sender is marked too.

**Whose accounts** is decided in one place, ``fetch_my_addresses``: the
accounts the calling localmail user is granted (operator ruling on #493). A
caller therefore never learns that some address belongs to an account it may
not see, and on a server with several users another person's account is not
"me". A caller with no access list (the CLI) compares with every account.

**Both sides are normalised by Postgres**, with one expression
(``address_key_sql``), and then compared for plain equality. The filter does
that comparison in SQL (``FROM_ME_SQL``); the hit field does it in Python
(``is_from_me``) over the key the row's SELECT returns (``SENDER_KEY_SQL``).
Python never lower-cases or trims an address itself, so the two cannot differ
on what ``lower()`` means for a non-ASCII address; they are bound by a
differential test over the same rows.

The field reads a key rather than selecting ``FROM_ME_SQL`` because that
fragment carries a parameter, and a parameter in a SELECT list would move
ahead of every WHERE parameter in statements whose composers are shared with
the plan tests and the EXPLAIN harness.

It lives under ``search/`` because ``search`` must not import ``api``, and
the listing and detail accessors in ``api`` read it too.
"""
from __future__ import annotations

from collections.abc import Collection

import psycopg

#: What "surrounding white space" is: space, tab, newline, carriage return.
#: ``btrim`` alone strips spaces only.
_TRIM_CHARS_SQL = "E' \\t\\n\\r'"


def address_key_sql(column: str) -> str:
    """The comparison key of the address in ``column``: trimmed, lower-cased."""
    return f"lower(btrim({column}, {_TRIM_CHARS_SQL}))"


#: A message's sender key, NULL when it has no sender. Holds no braces and no
#: percent sign, so it composes into ``str.format`` templates and psycopg
#: statements alike.
SENDER_KEY_SQL = address_key_sql("m.from_addr")

_ACCOUNT_KEY_SQL = address_key_sql("a.email_address")

#: True iff ``m``'s sender is one of the addresses in its one parameter, a
#: list of keys from ``fetch_my_addresses``. Never NULL (a message with no
#: sender is not from me), so ``NOT`` of it is the exact complement.
FROM_ME_SQL = f"COALESCE({SENDER_KEY_SQL} = ANY(%s), FALSE)"

# A blank address is nobody's: the column has no CHECK, and a blank key would
# make every message with a blank sender "mine".
_MY_ADDRESSES_SQL = (
    f"SELECT DISTINCT {_ACCOUNT_KEY_SQL} FROM accounts a"  # noqa: S608
    f" WHERE {_ACCOUNT_KEY_SQL} <> ''"
)
_GRANTED_ONLY_SQL = " AND a.id = ANY(%s)"


def fetch_my_addresses(
    conn: psycopg.Connection, *, allowed_account_ids: list[int] | None,
) -> tuple[str, ...]:
    """The address keys that count as "me" for this caller, sorted.

    ``allowed_account_ids`` is the caller's access list, and only those
    accounts' addresses are returned. ``None`` means there is no access list
    and returns every account's; an **empty** list is a real one that grants
    nothing and returns no address. The parameter has no default because
    ``None`` is the permissive reading, so it has to be written (#234).
    """
    sql, params = _MY_ADDRESSES_SQL, []
    if allowed_account_ids is not None:
        sql += _GRANTED_ONLY_SQL
        params = [list(allowed_account_ids)]
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return tuple(sorted(str(row[0]) for row in cur.fetchall()))


def is_from_me(sender_key: str | None, my_addresses: Collection[str]) -> bool:
    """Whether a row whose ``SENDER_KEY_SQL`` is ``sender_key`` is from me.

    ``my_addresses`` must come from ``fetch_my_addresses``: both sides are
    Postgres-normalised keys, compared as they are.
    """
    return sender_key is not None and sender_key in my_addresses
