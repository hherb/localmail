# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""``from_me`` on the wire: the search filter, the listing row, the message
detail, the MCP tool and the version counter (#493)."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg_pool import ConnectionPool

from localmail.api.browse import list_messages
from localmail.api.errors import ValidationFailed
from localmail.api.messages import get_message
from localmail.api.search import build_query_string, filter_key_error, run_search
from localmail.config import McpConfig, SearchConfig, ServeConfig
from localmail.db import open_pool
from localmail.mcp.server import _build_filters, build_mcp_server
from localmail.search.searcher import Searcher
from localmail.serve.app import create_app
from localmail.serve.routes.version import API_MINOR
from tests._search_response_fakes import empty_search_response

#: The first ``api_minor`` whose server knows ``from_me``.
_FROM_ME_API_MINOR = 9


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
            " from_addr, headers, raw_bytes, size_bytes, internal_date)"
            " VALUES (%s, %s, %s, 's', %s, '{}'::jsonb, 'r', 1,"
            " now() - make_interval(days => %s)) RETURNING id",
            (account_id, f"<m{n}>", n.to_bytes(32, "big"), from_addr, n))
        row = cur.fetchone()
        assert row is not None
        return int(row[0])


def _seed(conn: psycopg.Connection) -> tuple[dict[str, int], dict[str, int]]:
    """Two accounts of the caller's and one of somebody else's, with mail in
    ``mine`` from each of them, from a stranger and from nobody."""
    accounts = {"mine": _account(conn, "mine", "Me@Example.org"),
                "second": _account(conn, "second", "second@example.org"),
                "theirs": _account(conn, "theirs", "them@example.org")}
    senders = {"sent": "me@example.org", "from-second": "SECOND@example.org",
               "from-theirs": "them@example.org",
               "received": "vendor@shop.example", "anonymous": None}
    ids = {key: _message(conn, accounts["mine"], n, sender)
           for n, (key, sender) in enumerate(senders.items(), start=1)}
    conn.commit()
    return accounts, ids


# --- the structured filter ----------------------------------------------------

def test_the_filter_is_a_supported_key() -> None:
    assert filter_key_error({"from_me": True}) is None


@pytest.mark.parametrize("value, token", [(True, "from_me:true"),
                                          (False, "from_me:false")])
def test_the_filter_composes_its_operator(value: bool, token: str) -> None:
    assert build_query_string(free_text="invoice", filters={"from_me": value}) == (
        f"{token} invoice")


def test_a_null_filter_is_an_absent_one() -> None:
    assert build_query_string(free_text="invoice", filters={"from_me": None}) == "invoice"


@pytest.mark.parametrize("value", ["true", "false", 1, 0, "yes", [True]])
def test_a_value_that_is_not_a_boolean_is_refused_by_name(value: object) -> None:
    with pytest.raises(ValidationFailed, match="from_me: expected true, false or null"):
        build_query_string(free_text="", filters={"from_me": value})


@pytest.mark.parametrize("allowed", [[], [1]])
def test_a_filter_contradicting_the_query_is_refused_before_any_search(allowed) -> None:
    """Also from a caller granted nothing, whose empty page would otherwise
    read as "no such mail"."""
    searcher = MagicMock()
    with pytest.raises(ValidationFailed, match="from_me: 'true' and 'false' contradict"):
        run_search(searcher=searcher, free_text="invoice from_me:false",
                   filters={"from_me": True}, limit=10,
                   allowed_account_ids=allowed, user_id=1)
    searcher.search.assert_not_called()


# --- HTTP ---------------------------------------------------------------------

@pytest.fixture
def client(db_dsn, db_conn, api_user, api_token):
    accounts, ids = _seed(db_conn)
    with db_conn.cursor() as cur:
        for name in ("mine", "second"):
            cur.execute("INSERT INTO user_accounts (user_id, account_id) VALUES (%s, %s)",
                        (api_user.id, accounts[name]))
    db_conn.commit()
    pool = open_pool(db_dsn)
    searcher = Searcher(pool=pool, cfg=SearchConfig(), embeddings=None,
                        reranker=None, rewriter=None)
    # No safe horizon, or /v1/changes holds the just-seeded rows back.
    http = TestClient(create_app(
        db_dsn=db_dsn, searcher=searcher,
        serve_config=ServeConfig(changes_safe_horizon_s=0)))
    http.headers.update({"Authorization": f"Bearer {api_token}"})
    try:
        yield http, ids
    finally:
        pool.close()


def _expected(ids: dict[str, int]) -> dict[str, bool]:
    mine = {"sent", "from-second"}
    return {str(mid): key in mine for key, mid in ids.items()}


def test_every_search_hit_carries_the_flag(client) -> None:
    http, ids = client
    r = http.post("/v1/search", json={"query": "", "limit": 50})
    assert r.status_code == 200, r.text
    assert {h["message_id"]: h["from_me"] for h in r.json()["results"]} == _expected(ids)


@pytest.mark.parametrize("wanted", [True, False])
def test_the_search_filter_keeps_one_side(client, wanted: bool) -> None:
    http, ids = client
    r = http.post("/v1/search", json={"query": "", "limit": 50,
                                      "filters": {"from_me": wanted}})
    assert r.status_code == 200, r.text
    assert {h["message_id"] for h in r.json()["results"]} == {
        mid for mid, mine in _expected(ids).items() if mine is wanted}


@pytest.mark.parametrize("value", ["true", "false", 1, 0, "yes"])
def test_the_route_refuses_a_non_boolean_filter_by_name(client, value) -> None:
    """Not coerced: pydantic's lax ``bool`` reads ``"yes"`` and ``1`` as true,
    which is a filter the caller never stated."""
    http, _ = client
    r = http.post("/v1/search", json={"query": "", "filters": {"from_me": value}})
    assert r.status_code == 400, r.text
    assert r.headers["content-type"].startswith("application/problem+json")
    assert "from_me" in r.json()["detail"]


def test_every_listing_row_carries_the_flag(client) -> None:
    http, ids = client
    r = http.get("/v1/messages", params={"limit": 50})
    assert r.status_code == 200, r.text
    assert {m["message_id"]: m["from_me"] for m in r.json()["messages"]} == _expected(ids)


@pytest.mark.parametrize("params", [{}, {"since": "0"}])
def test_every_changes_row_carries_the_flag(client, params) -> None:
    """Both branches: the initial load and the rows after a cursor."""
    http, ids = client
    r = http.get("/v1/changes", params=params)
    assert r.status_code == 200, r.text
    assert {m["message_id"]: m["from_me"]
            for m in r.json()["new_messages"]} == _expected(ids)


def test_the_message_detail_carries_the_flag(client) -> None:
    http, ids = client
    got = {}
    for mid in ids.values():
        r = http.get(f"/v1/messages/{mid}")
        assert r.status_code == 200, r.text
        got[str(mid)] = r.json()["from_me"]
    assert got == _expected(ids)


def test_the_version_announces_it(client) -> None:
    http, _ = client
    assert API_MINOR >= _FROM_ME_API_MINOR
    assert http.get("/v1/version").json()["api_minor"] >= _FROM_ME_API_MINOR


# --- the accessors' own scope -------------------------------------------------

def test_a_listing_marks_only_the_callers_own_accounts(db_conn) -> None:
    accounts, ids = _seed(db_conn)
    rows = list_messages(db_conn, allowed_account_ids=[accounts["mine"]], limit=50)
    assert {m["message_id"] for m in rows["messages"] if m["from_me"]} == {
        str(ids["sent"])}


def test_a_detail_marks_only_the_callers_own_accounts(db_conn) -> None:
    accounts, ids = _seed(db_conn)
    only_mine = [accounts["mine"]]
    assert get_message(db_conn, ids["sent"],
                       allowed_account_ids=only_mine)["from_me"] is True
    assert get_message(db_conn, ids["from-second"],
                       allowed_account_ids=only_mine)["from_me"] is False
    assert get_message(db_conn, ids["from-second"],
                       allowed_account_ids=[accounts["mine"], accounts["second"]],
                       )["from_me"] is True
    assert get_message(db_conn, ids["anonymous"],
                       allowed_account_ids=only_mine)["from_me"] is False


def test_narrowing_a_listing_does_not_narrow_who_i_am(db_conn) -> None:
    """``account_ids`` filters the rows; the caller's other account is still
    theirs."""
    accounts, ids = _seed(db_conn)
    rows = list_messages(
        db_conn, allowed_account_ids=[accounts["mine"], accounts["second"]],
        account_ids=[accounts["mine"]], limit=50)
    assert {m["message_id"] for m in rows["messages"] if m["from_me"]} == {
        str(ids["sent"]), str(ids["from-second"])}


def test_a_listing_page_past_the_first_keeps_the_flag(db_conn) -> None:
    accounts, ids = _seed(db_conn)
    allowed = [accounts["mine"], accounts["second"]]
    seen: dict[str, bool] = {}
    cursor = None
    for _ in range(len(ids) + 1):
        page = list_messages(db_conn, allowed_account_ids=allowed, limit=2,
                             cursor=cursor)
        seen.update({m["message_id"]: m["from_me"] for m in page["messages"]})
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == _expected(ids)


# --- MCP ----------------------------------------------------------------------

def _search_tool(db_dsn: str):
    pool = ConnectionPool(db_dsn, min_size=1, max_size=2, open=True)
    try:
        server = build_mcp_server(pool, searcher=None, config=McpConfig(enabled=True))
        return {t.name: t for t in asyncio.run(server.list_tools())}["search"]
    finally:
        pool.close()


def test_the_mcp_search_tool_publishes_the_filter(db_dsn) -> None:
    prop = (_search_tool(db_dsn).inputSchema or {})["properties"]["from_me"]
    assert {"type": "boolean"} in prop["anyOf"]
    assert prop["default"] is None


def test_the_mcp_tool_tells_the_agent_what_the_flag_is_worth(db_dsn) -> None:
    """The published text is the half an agent reads (#308): it must say the
    flag repeats the ``From:`` header, which anyone can write."""
    tool = _search_tool(db_dsn)
    prop = (tool.inputSchema or {})["properties"]["from_me"]["description"]
    assert "From:" in prop and "proof" in prop
    assert "from_me" in (tool.description or "")


@pytest.mark.parametrize("wanted", [True, False])
def test_the_mcp_search_tool_forwards_the_filter(db_dsn, monkeypatch, wanted) -> None:
    """Through ``call_tool``, so the tool's own body is what is tested: an
    argument it accepted and did not pass on would be a filter dropped with
    a 200 (#364)."""
    import localmail.mcp.server as server_mod

    seen: dict = {}

    def _recording_tool_search(**kwargs):
        seen.update(kwargs)
        return empty_search_response()

    monkeypatch.setattr(server_mod.tools, "tool_search", _recording_tool_search)
    monkeypatch.setattr(server_mod, "_current_user_id", lambda: 1)
    pool = ConnectionPool(db_dsn, min_size=1, max_size=2, open=True)
    try:
        server = build_mcp_server(pool, searcher=object(),  # type: ignore[arg-type]
                                  config=McpConfig(enabled=True))
        asyncio.run(server.call_tool("search", {"from_me": wanted}))
    finally:
        pool.close()
    assert seen["filters"] == {"from_me": wanted}


@pytest.mark.parametrize("value", ["yes", "true", 1, 0, "no"])
def test_the_mcp_search_tool_refuses_a_non_boolean(db_dsn, monkeypatch, value) -> None:
    """The SDK's argument model is lax by default and read ``"yes"`` and
    ``1`` as true, a filter the agent never stated; nothing must be searched."""
    import localmail.mcp.server as server_mod
    from mcp.server.fastmcp.exceptions import ToolError

    called: list[dict] = []
    monkeypatch.setattr(server_mod.tools, "tool_search",
                        lambda **kwargs: called.append(kwargs))
    monkeypatch.setattr(server_mod, "_current_user_id", lambda: 1)
    pool = ConnectionPool(db_dsn, min_size=1, max_size=2, open=True)
    try:
        server = build_mcp_server(pool, searcher=object(),  # type: ignore[arg-type]
                                  config=McpConfig(enabled=True))
        with pytest.raises(ToolError, match="from_me"):
            asyncio.run(server.call_tool("search", {"from_me": value}))
    finally:
        pool.close()
    assert called == []


@pytest.mark.parametrize("wanted", [True, False])
def test_the_mcp_filter_keeps_false(wanted: bool) -> None:
    """``False`` is a filter, not an absent one."""
    filters = _build_filters(
        account_ids=None, folder_ids=None, date_from=None, date_to=None,
        from_addr=None, to=None, subject=None, attachment_name=None,
        has_attachment=None, lang=None, from_me=wanted)
    assert filters == {"from_me": wanted}
