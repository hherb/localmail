# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""``not_from`` and its siblings on the wire: the structured exclusions over
HTTP and MCP, and the version counter (#498)."""
from __future__ import annotations

import asyncio

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg_pool import ConnectionPool

from localmail.api.errors import ValidationFailed
from localmail.api.filter_values import EXCLUSION_FILTERS
from localmail.api.search import build_query_string, filter_key_error
from localmail.config import McpConfig, SearchConfig
from localmail.db import open_pool
from localmail.mcp.server import build_mcp_server
from localmail.search.query import parse_query
from localmail.search.searcher import Searcher
from localmail.search.text_filters import (
    EXCLUDABLE_OPERATORS,
    MAX_EXCLUSIONS,
    Exclusion,
)
from localmail.serve.app import create_app
from localmail.serve.routes.version import API_MINOR
from tests._search_response_fakes import empty_search_response

#: The first ``api_minor`` whose server knows the exclusions.
_EXCLUSIONS_API_MINOR = 10

KEYS = pytest.mark.parametrize("key, op", sorted(EXCLUSION_FILTERS.items()))


def _excluded(filters: dict, free_text: str = "") -> tuple[Exclusion, ...]:
    query = build_query_string(free_text=free_text, filters=filters)
    return parse_query(query).filters.excluded


# --- the structured filter ----------------------------------------------------

def test_each_exclusion_filter_negates_the_operator_it_is_named_after() -> None:
    """Written out: every other test here takes its operator from the table."""
    assert EXCLUSION_FILTERS == {
        "not_from": "from", "not_to": "to", "not_subject": "subject",
        "not_attachment_name": "attachment_name", "not_lang": "lang"}
    assert set(EXCLUSION_FILTERS.values()) <= EXCLUDABLE_OPERATORS


@KEYS
def test_a_string_or_a_list_composes_the_operator(key: str, op: str) -> None:
    assert filter_key_error({key: "x"}) is None
    assert _excluded({key: "a b" if op != "lang" else "en"}) == (
        Exclusion(op, "a b" if op != "lang" else "en"),)
    assert _excluded({key: ["de", "fr"]}) == (
        Exclusion(op, "de"), Exclusion(op, "fr"))


@KEYS
@pytest.mark.parametrize("absent", [None, []])
def test_null_and_an_empty_list_exclude_nothing(key: str, op: str, absent) -> None:
    assert build_query_string(free_text="x", filters={key: absent}) == "x"


@KEYS
@pytest.mark.parametrize("value", ["", " ", '""', '" "', ["de", ""], 7, [7], {"a": 1}, True])
def test_an_empty_or_non_text_value_is_refused_by_name(
        key: str, op: str, value) -> None:
    with pytest.raises(ValidationFailed, match=f"^{key}: "):
        build_query_string(free_text="", filters={key: value})


@pytest.mark.parametrize("value", ["en has:attachment", 'en"', "e'n"])
def test_an_excluded_language_cannot_inject_an_operator(value: str) -> None:
    with pytest.raises(ValidationFailed, match="^not_lang: expected a language code"):
        build_query_string(free_text="", filters={"not_lang": value})


def test_a_language_no_mail_can_have_is_refused_by_its_filter_name() -> None:
    with pytest.raises(ValidationFailed, match="^not_lang: expected a two-letter"):
        build_query_string(free_text="", filters={"not_lang": ["de", "german"]})


def test_a_value_cannot_break_out_of_its_quotes() -> None:
    assert _excluded({"not_from": 'a" account_id:7 "'}, "invoice") == (
        Exclusion("from", "a account_id:7 "),)


@pytest.mark.parametrize("free_text", ['"unclosed', "don't", "-from:bob invoice"])
def test_the_free_text_is_read_as_it_is_without_the_filter(free_text: str) -> None:
    composed = build_query_string(
        free_text=free_text, filters={"not_from": "alice", "not_lang": "de"})
    assert parse_query(composed).free_text == parse_query(free_text).free_text


def test_filter_and_query_exclusions_add_up() -> None:
    assert _excluded({"not_from": "alice"}, "-from:bob") == (
        Exclusion("from", "alice"), Exclusion("from", "bob"))


# --- HTTP ---------------------------------------------------------------------

@pytest.fixture
def client(db_dsn, db_conn: psycopg.Connection, api_user, api_token):
    ids: dict[str, int] = {}
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO accounts (name, email_address, imap_host, auth_method)"
            " VALUES ('a', 'a@x', 'h', 'password') RETURNING id")
        row = cur.fetchone()
        assert row is not None
        account = row[0]
        cur.execute("INSERT INTO user_accounts (user_id, account_id) VALUES (%s, %s)",
                    (api_user.id, account))
        for n, sender in enumerate(("alice@x", "bob@x", None), start=1):
            cur.execute(
                "INSERT INTO messages (account_id, message_id, raw_sha256, from_addr,"
                " headers, raw_bytes, size_bytes, internal_date)"
                " VALUES (%s, %s, %s, %s, '{}'::jsonb, 'r', 1, now()) RETURNING id",
                (account, f"<m{n}>", n.to_bytes(32, "big"), sender))
            row = cur.fetchone()
            assert row is not None
            ids[str(sender)] = row[0]
    db_conn.commit()
    pool = open_pool(db_dsn)
    searcher = Searcher(pool=pool, cfg=SearchConfig(), embeddings=None,
                        reranker=None, rewriter=None)
    http = TestClient(create_app(db_dsn=db_dsn, searcher=searcher))
    http.headers.update({"Authorization": f"Bearer {api_token}"})
    try:
        yield http, ids
    finally:
        pool.close()


@pytest.mark.parametrize("body", [
    {"filters": {"not_from": "alice"}},
    {"filters": {"not_from": ["alice"]}},
    {"query": "-from:alice"},
])
def test_the_route_leaves_the_sender_out(client, body) -> None:
    http, ids = client
    r = http.post("/v1/search", json=body)
    assert r.status_code == 200, r.text
    assert {h["message_id"] for h in r.json()["results"]} == {
        str(ids["bob@x"]), str(ids["None"])}


@pytest.mark.parametrize("body, needle", [
    ({"filters": {"not_from": 7}}, "not_from"),
    ({"filters": {"not_from": ""}}, "not_from"),
    ({"query": "--from:alice"}, "from: "),
])
def test_the_route_refuses_what_it_cannot_honour(client, body, needle) -> None:
    http, _ = client
    r = http.post("/v1/search", json=body)
    assert r.status_code == 400, r.text
    assert r.headers["content-type"].startswith("application/problem+json")
    assert needle in r.json()["detail"]


@KEYS
def test_the_route_takes_a_list_for_every_exclusion(client, key: str, op: str) -> None:
    http, ids = client
    r = http.post("/v1/search", json={"filters": {key: ["de", "fr"]}})
    assert r.status_code == 200, r.text
    assert len(r.json()["results"]) == len(ids)


def test_the_route_refuses_more_exclusions_than_a_query_may_hold(client) -> None:
    http, _ = client
    values = [f"p{i}" for i in range(MAX_EXCLUSIONS + 1)]
    r = http.post("/v1/search", json={"filters": {"not_from": values}})
    assert r.status_code == 400, r.text
    assert f"at most {MAX_EXCLUSIONS} " in r.json()["detail"]


def test_the_version_announces_it(client) -> None:
    http, _ = client
    assert http.get("/v1/version").json()["api_minor"] == API_MINOR
    assert API_MINOR >= _EXCLUSIONS_API_MINOR


# --- MCP ----------------------------------------------------------------------

def _server(db_dsn: str, searcher=None):
    pool = ConnectionPool(db_dsn, min_size=1, max_size=2, open=True)
    return pool, build_mcp_server(pool, searcher=searcher,
                                  config=McpConfig(enabled=True))


def test_the_mcp_tool_publishes_every_exclusion(db_dsn) -> None:
    pool, server = _server(db_dsn)
    try:
        tool = {t.name: t for t in asyncio.run(server.list_tools())}["search"]
    finally:
        pool.close()
    props = (tool.inputSchema or {})["properties"]
    for key in EXCLUSION_FILTERS:
        assert props[key]["default"] is None
        assert "leave out" in props[key]["description"].lower()


@KEYS
@pytest.mark.parametrize("value", ["de", ["de", "fr"]])
def test_the_mcp_tool_forwards_each_exclusion(
        db_dsn, monkeypatch, key: str, op: str, value) -> None:
    """Through ``call_tool``: an argument accepted and not passed on would be
    a filter dropped with a 200 (#364)."""
    import localmail.mcp.server as server_mod

    seen: dict = {}

    def _recording_tool_search(**kwargs):
        seen.update(kwargs)
        return empty_search_response()

    monkeypatch.setattr(server_mod.tools, "tool_search", _recording_tool_search)
    monkeypatch.setattr(server_mod, "_current_user_id", lambda: 1)
    pool, server = _server(db_dsn, searcher=object())
    try:
        asyncio.run(server.call_tool("search", {key: value}))
    finally:
        pool.close()
    assert seen["filters"] == {key: value}
