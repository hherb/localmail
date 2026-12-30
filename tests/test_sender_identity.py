# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""The one rule for "the user sent this message" (#493).

The filter decides it in SQL (``FROM_ME_SQL``) and the hit field in Python
(``is_from_me`` over ``SENDER_KEY_SQL``), so the two are bound here by a
differential test over the same rows, the ``ALLOWLISTED_WHERE_SQL``
arrangement.
"""
from __future__ import annotations

import inspect

import psycopg
import pytest
from psycopg.types.json import Jsonb

from localmail.search.sender_identity import (
    FROM_ME_SQL,
    SENDER_KEY_SQL,
    fetch_my_addresses,
    is_from_me,
)

#: ``from_addr`` values and whether each is the account ``me@example.org``.
_SENDERS: list[tuple[str | None, bool]] = [
    ("me@example.org", True),
    ("ME@Example.ORG", True),
    ("  me@example.org\t\r\n", True),
    ("me@example.org.evil", False),
    ("notme@example.org", False),
    ("stranger@elsewhere.net", False),
    ("", False),
    ("   ", False),
    (None, False),
]


def _account(conn: psycopg.Connection, name: str, address: str) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO accounts (name, email_address, imap_host, auth_method)"
            " VALUES (%s, %s, 'h', 'password') RETURNING id", (name, address))
        row = cur.fetchone()
        assert row is not None
        return int(row[0])


def _message(conn: psycopg.Connection, account_id: int, n: int,
             from_addr: str | None) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO messages (account_id, message_id, raw_sha256, subject,"
            " from_addr, headers, raw_bytes, size_bytes)"
            " VALUES (%s, %s, %s, 's', %s, '{}'::jsonb, 'r', 1) RETURNING id",
            (account_id, f"<m{n}>", n.to_bytes(32, "big"), from_addr))
        row = cur.fetchone()
        assert row is not None
        return int(row[0])


# --- the pure half -----------------------------------------------------------

def test_a_sender_among_my_addresses_is_me() -> None:
    assert is_from_me("me@example.org", ("me@example.org", "b@x")) is True


def test_any_other_sender_is_not_me() -> None:
    assert is_from_me("you@example.org", ("me@example.org",)) is False


def test_a_message_without_a_sender_is_not_me() -> None:
    assert is_from_me(None, ("me@example.org",)) is False


def test_nobody_is_me_without_addresses() -> None:
    assert is_from_me("me@example.org", ()) is False


def test_the_sql_fragments_compose_into_format_templates() -> None:
    """``SENDER_KEY_SQL`` sits in ``str.format`` templates and psycopg
    statements, so it may hold neither braces nor a percent sign; the
    filter's one ``%s`` is its only placeholder."""
    assert "{" not in SENDER_KEY_SQL and "}" not in SENDER_KEY_SQL
    assert "%" not in SENDER_KEY_SQL
    assert FROM_ME_SQL.count("%") == 1 and FROM_ME_SQL.count("%s") == 1


def test_whose_addresses_must_be_written_at_the_call_site() -> None:
    """``None`` means "every account", the permissive reading, so it must
    not be reachable by forgetting the argument (#234's shape)."""
    param = inspect.signature(fetch_my_addresses).parameters["allowed_account_ids"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty


# --- whose addresses ---------------------------------------------------------

def test_my_addresses_are_those_of_the_accounts_i_may_see(db_conn) -> None:
    mine = _account(db_conn, "mine", " Me@Example.org ")
    also = _account(db_conn, "also", "second@example.org")
    _account(db_conn, "theirs", "them@example.org")
    assert fetch_my_addresses(db_conn, allowed_account_ids=[mine, also]) == (
        "me@example.org", "second@example.org")
    assert fetch_my_addresses(db_conn, allowed_account_ids=[mine]) == (
        "me@example.org",)


def test_no_access_list_means_every_account(db_conn) -> None:
    _account(db_conn, "mine", "me@example.org")
    _account(db_conn, "theirs", "them@example.org")
    assert fetch_my_addresses(db_conn, allowed_account_ids=None) == (
        "me@example.org", "them@example.org")


def test_an_empty_access_list_has_no_addresses(db_conn) -> None:
    """An empty list is a real grant-nothing list, not "no list": read as
    falsy it would hand back every account's address."""
    _account(db_conn, "mine", "me@example.org")
    assert fetch_my_addresses(db_conn, allowed_account_ids=[]) == ()


def test_two_accounts_with_one_address_give_it_once(db_conn) -> None:
    _account(db_conn, "imap", "me@example.org")
    _account(db_conn, "archive", "ME@example.org")
    assert fetch_my_addresses(db_conn, allowed_account_ids=None) == (
        "me@example.org",)


def _other_addresses(conn: psycopg.Connection, account_id: int,
                     addresses: list[str | None]) -> None:
    conn.execute("UPDATE accounts SET other_addresses = %s WHERE id = %s",
                 (Jsonb(addresses), account_id))


def test_an_accounts_other_addresses_are_mine_too(db_conn) -> None:
    mine = _account(db_conn, "mine", "me@example.org")
    _other_addresses(db_conn, mine, [" Old@Example.net ", "a.lias+x@gmail.com"])
    assert fetch_my_addresses(db_conn, allowed_account_ids=[mine]) == (
        "alias@gmail.com", "me@example.org", "old@example.net")


def test_other_addresses_of_an_account_i_may_not_see_stay_hidden(db_conn) -> None:
    mine = _account(db_conn, "mine", "me@example.org")
    theirs = _account(db_conn, "theirs", "them@example.org")
    _other_addresses(db_conn, theirs, ["old-them@example.org"])
    assert fetch_my_addresses(db_conn, allowed_account_ids=[mine]) == (
        "me@example.org",)


def test_a_blank_or_null_other_address_is_nobody(db_conn) -> None:
    mine = _account(db_conn, "mine", "me@example.org")
    _other_addresses(db_conn, mine, ["  ", None])
    assert fetch_my_addresses(db_conn, allowed_account_ids=[mine]) == (
        "me@example.org",)


def test_other_addresses_must_be_a_list(db_conn) -> None:
    """A scalar would make every from_me lookup fail, not just this account's."""
    mine = _account(db_conn, "mine", "me@example.org")
    with pytest.raises(psycopg.errors.CheckViolation):
        db_conn.execute("UPDATE accounts SET other_addresses = %s WHERE id = %s",
                        (Jsonb("old@example.net"), mine))


def test_a_blank_account_address_is_nobody(db_conn) -> None:
    """No writer stores one, but the column has no CHECK; a blank key must
    not make every message with a blank sender "mine"."""
    _account(db_conn, "blank", "   ")
    assert fetch_my_addresses(db_conn, allowed_account_ids=None) == ()


# --- Gmail reads one mailbox under several spellings --------------------------

#: Senders, and whether each is the Gmail mailbox ``horst.herb@gmail.com``.
#: Found on a live archive: the account was stored with the dot, 3,469
#: messages were sent without it, and 39 messages were marked.
_GMAIL_SENDERS: list[tuple[str, bool]] = [
    ("horst.herb@gmail.com", True),
    ("horstherb@gmail.com", True),
    ("H.o.r.s.t.Herb@GMAIL.com", True),
    ("horstherb+lists@gmail.com", True),
    ("horst.herb+a+b@gmail.com", True),
    ("horstherb@googlemail.com", True),
    ("horstherbx@gmail.com", False),
    ("horstherb@gmail.com.au", False),
    ("horstherb@notgmail.com", False),
    ("horstherb@gmailxcom", False),
    ("horstherb@example.org", False),
]

#: A domain that is not Gmail's keeps its dots and its ``+suffix``: a Google
#: Workspace domain, like any other, may give ``a.b`` and ``ab`` to two people.
_OTHER_SENDERS: list[tuple[str, bool]] = [
    ("first.last@example.org", True),
    ("firstlast@example.org", False),
    ("first.last+x@example.org", False),
]


def _marked(conn: psycopg.Connection, account_address: str,
            senders: list[tuple[str, bool]]) -> tuple[dict[int, bool], tuple[str, ...]]:
    account = _account(conn, "mine", account_address)
    expected = {_message(conn, account, n, sender): mine
                for n, (sender, mine) in enumerate(senders, start=1)}
    conn.commit()
    return expected, fetch_my_addresses(conn, allowed_account_ids=None)


@pytest.mark.parametrize("account_address", [
    "horst.herb@gmail.com", "HorstHerb@Gmail.com", "horst.herb@googlemail.com",
    "horstherb+archive@gmail.com",
])
def test_a_gmail_mailbox_is_me_under_every_spelling(db_conn, account_address) -> None:
    expected, addresses = _marked(db_conn, account_address, _GMAIL_SENDERS)
    assert addresses == ("horstherb@gmail.com",)
    mine = {mid for mid, is_mine in expected.items() if is_mine}
    assert _from_me_ids(db_conn, addresses) == mine
    assert _field_ids(db_conn, addresses) == mine
    assert _from_me_ids(db_conn, addresses, negate=True) == set(expected) - mine


def test_another_domain_keeps_its_dots_and_suffixes(db_conn) -> None:
    expected, addresses = _marked(db_conn, "First.Last@example.org", _OTHER_SENDERS)
    assert addresses == ("first.last@example.org",)
    mine = {mid for mid, is_mine in expected.items() if is_mine}
    assert _from_me_ids(db_conn, addresses) == mine
    assert _field_ids(db_conn, addresses) == mine


# --- the filter and the field agree ------------------------------------------

def _from_me_ids(conn: psycopg.Connection, addresses: tuple[str, ...],
                 *, negate: bool = False) -> set[int]:
    clause = f"NOT {FROM_ME_SQL}" if negate else FROM_ME_SQL
    with conn.cursor() as cur:
        cur.execute(f"SELECT m.id FROM messages m WHERE {clause}",  # noqa: S608
                    (list(addresses),))
        return {int(r[0]) for r in cur.fetchall()}


def _field_ids(conn: psycopg.Connection, addresses: tuple[str, ...]) -> set[int]:
    with conn.cursor() as cur:
        cur.execute(f"SELECT m.id, {SENDER_KEY_SQL} FROM messages m")  # noqa: S608
        return {int(mid) for mid, key in cur.fetchall() if is_from_me(key, addresses)}


def _seed_senders(conn: psycopg.Connection) -> dict[int, bool]:
    account = _account(conn, "mine", "Me@Example.org")
    expected = {
        _message(conn, account, n, sender): mine
        for n, (sender, mine) in enumerate(_SENDERS, start=1)
    }
    conn.commit()
    return expected


def test_the_filter_marks_exactly_my_mail(db_conn) -> None:
    expected = _seed_senders(db_conn)
    addresses = fetch_my_addresses(db_conn, allowed_account_ids=None)
    assert _from_me_ids(db_conn, addresses) == {
        mid for mid, mine in expected.items() if mine}


def test_the_field_agrees_with_the_filter(db_conn) -> None:
    _seed_senders(db_conn)
    addresses = fetch_my_addresses(db_conn, allowed_account_ids=None)
    assert _field_ids(db_conn, addresses) == _from_me_ids(db_conn, addresses)
    assert _field_ids(db_conn, addresses)  # not vacuously


def test_not_from_me_is_the_exact_complement(db_conn) -> None:
    """The fragment is never NULL, so ``NOT`` of it keeps a message with no
    sender instead of dropping it from both halves."""
    expected = _seed_senders(db_conn)
    addresses = fetch_my_addresses(db_conn, allowed_account_ids=None)
    assert _from_me_ids(db_conn, addresses, negate=True) == {
        mid for mid, mine in expected.items() if not mine}


@pytest.mark.parametrize("negate", [False, True])
def test_without_addresses_nothing_is_from_me(db_conn, negate: bool) -> None:
    expected = _seed_senders(db_conn)
    got = _from_me_ids(db_conn, (), negate=negate)
    assert got == (set(expected) if negate else set())
