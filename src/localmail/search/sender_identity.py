# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The one rule for "the user sent this message" (#493).

A message is *from me* when its sender address equals an address of one of
the caller's accounts (its ``email_address``, which is also the IMAP login,
or one of its ``other_addresses``), compared without regard to case and surrounding white
space, and for Gmail without regard to the spellings Gmail itself treats as
one mailbox (``address_key_sql``). It repeats the ``From:`` header and proves nothing: a message that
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


#: The domains under which Gmail delivers one mailbox, and the one a key is
#: written with. For these, and only these, the dots in the local part and a
#: ``+suffix`` do not name a different mailbox. Any other domain keeps both:
#: a Google Workspace domain, like any mail host, may give ``a.b`` and ``ab``
#: to two people.
_GMAIL_DOMAINS = ("gmail.com", "googlemail.com")
_GMAIL_KEY_DOMAIN = "gmail.com"

# `[.]`, not a backslash: the fragment is pasted into Python and SQL literals.
_GMAIL_ADDRESS_RE = "@(" + "|".join(
    d.replace(".", "[.]") for d in _GMAIL_DOMAINS) + ")$"


def address_key_sql(column: str) -> str:
    """The comparison key of the address in ``column``.

    Trimmed and lower-cased. A Gmail address is further reduced to the
    mailbox it names: without the dots in its local part, without a
    ``+suffix``, under ``gmail.com``. Without that an account stored as
    ``first.last@gmail.com`` does not match its own sent mail, which Gmail
    writes as ``firstlast@gmail.com`` when that is how the mailbox was
    registered: on one live archive 39 messages were marked where 3,508
    were the user's. NULL for a NULL column.
    """
    plain = f"lower(btrim({column}, {_TRIM_CHARS_SQL}))"
    # Everything before the last `@`, so a quoted local part holding one
    # stays whole.
    local = f"regexp_replace({plain}, '@[^@]*$', '')"
    mailbox = f"replace(split_part({local}, '+', 1), '.', '')"
    return (f"(CASE WHEN {plain} ~ '{_GMAIL_ADDRESS_RE}'"
            f" THEN {mailbox} || '@{_GMAIL_KEY_DOMAIN}' ELSE {plain} END)")


#: A message's sender key, NULL when it has no sender. Holds no braces and no
#: percent sign, so it composes into ``str.format`` templates and psycopg
#: statements alike.
SENDER_KEY_SQL = address_key_sql("m.from_addr")

_ACCOUNT_KEY_SQL = address_key_sql("a.address")

#: True iff ``m``'s sender is one of the addresses in its one parameter, a
#: list of keys from ``fetch_my_addresses``. Never NULL (a message with no
#: sender is not from me), so ``NOT`` of it is the exact complement.
FROM_ME_SQL = f"COALESCE({SENDER_KEY_SQL} = ANY(%s), FALSE)"

# A blank address is nobody's: neither column has a CHECK against one, and a
# blank key would make every message with a blank sender "mine".
_MY_ADDRESSES_SQL = (
    f"SELECT DISTINCT {_ACCOUNT_KEY_SQL} FROM ("  # noqa: S608
    "SELECT id, email_address AS address FROM accounts"
    " UNION ALL"
    " SELECT id, jsonb_array_elements_text(other_addresses) FROM accounts) a"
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
