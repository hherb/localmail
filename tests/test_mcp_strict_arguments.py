# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""Every MCP tool refuses an argument it does not declare, by name (#368).

The SDK's argument model drops such an argument, so a misspelled filter
returned unfiltered results with nothing to say so. Driven through
``call_tool``, which is where the SDK enters; ``test_mcp_integration.py`` holds
the same refusal over the wire, so an SDK that stops entering there fails a test.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from psycopg_pool import ConnectionPool

from localmail.config import McpConfig

pytest.importorskip("mcp")  # the [mcp] extra (mcp SDK) gates this module

from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

import localmail.mcp.server as server_mod  # noqa: E402
from localmail.mcp import build_as_provider, build_mcp_server  # noqa: E402

from tests._search_response_fakes import empty_search_response  # noqa: E402

#: Each tool with arguments it accepts, so only the unknown one is at fault.
VALID_CALLS: dict[str, dict[str, Any]] = {
    "search": {"query": "invoice"},
    "get_message": {"message_id": "1"},
    "get_attachment": {"sha256": "00"},
    "list_messages": {"limit": 1},
    "list_accounts": {},
}

#: A value for every argument `search` documents. Each differs from its
#: parameter's default, so one that is dropped on the way is noticed.
EVERY_SEARCH_ARGUMENT: dict[str, Any] = {
    "query": "invoice", "sort": "date", "sort_order": "asc", "limit": 7,
    "cursor": "c", "account_ids": ["1"], "folder_ids": ["2"],
    "date_from": "2026-01-01", "date_to": "2026-02-01", "from_addr": "a",
    "to": "b", "subject": "s", "attachment_name": "n", "has_attachment": True,
    "lang": "en", "from_me": False, "not_from": "c", "not_to": ["d"],
    "not_subject": "e", "not_attachment_name": "f", "not_lang": "de",
    "smart": True,
}


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What reached the search body; empty when the call was refused."""
    recorded: dict[str, Any] = {}

    def _record(**kwargs: Any) -> Any:
        recorded.update(kwargs)
        return empty_search_response()

    monkeypatch.setattr(server_mod.tools, "tool_search", _record)
    monkeypatch.setattr(server_mod, "_current_user_id", lambda: 1)
    return recorded


@pytest.fixture
def server(db_dsn: str) -> Iterator[FastMCP]:
    pool = ConnectionPool(db_dsn, min_size=1, max_size=2, open=True)
    try:
        yield build_mcp_server(pool, searcher=object(),  # type: ignore[arg-type]
                               config=McpConfig(enabled=True))
    finally:
        pool.close()


def _call(server: FastMCP, tool: str, arguments: dict[str, Any]) -> Any:
    return asyncio.run(server.call_tool(tool, arguments))


def test_the_calls_below_cover_every_tool(server: FastMCP) -> None:
    assert VALID_CALLS.keys() == {t.name for t in asyncio.run(server.list_tools())}


@pytest.mark.parametrize("tool", VALID_CALLS)
def test_every_tool_refuses_an_unknown_argument_by_name(
    server: FastMCP, seen: dict[str, Any], tool: str,
) -> None:
    with pytest.raises(ToolError, match=f"{tool}: unknown argument 'bogus'"):
        _call(server, tool, {**VALID_CALLS[tool], "bogus": 1})
    assert seen == {}


@pytest.mark.parametrize("arguments, named", [
    ({"has_attachments": True}, "'has_attachments' (did you mean 'has_attachment'?)"),
    ({"filters": {"has_attachment": True}}, "'filters'"),
    ({"from": "alice"}, "'from'"),
    ({"fields": ["id"], "snippet_chars": 80}, "arguments 'fields', 'snippet_chars'"),
    ({"has_attachments": None}, "'has_attachments'"),
])
def test_search_refuses_the_slips_an_agent_is_likely_to_make(
    server: FastMCP, seen: dict[str, Any], arguments: dict[str, Any], named: str,
) -> None:
    with pytest.raises(ToolError) as refused:
        _call(server, "search", {"query": "", **arguments})
    assert named in str(refused.value)
    assert "from_addr" in str(refused.value), "the message must list what is supported"
    assert seen == {}


def test_search_still_takes_every_argument_it_documents(
    server: FastMCP, seen: dict[str, Any],
) -> None:
    [schema] = [t.inputSchema for t in asyncio.run(server.list_tools())
                if t.name == "search"]
    assert EVERY_SEARCH_ARGUMENT.keys() == schema["properties"].keys()
    _call(server, "search", EVERY_SEARCH_ARGUMENT)
    top_level = {"query", "sort", "sort_order", "limit", "cursor", "smart"}
    assert {k: seen[k] for k in top_level} == {
        k: EVERY_SEARCH_ARGUMENT[k] for k in top_level}
    assert seen["filters"] == {
        {"from_addr": "from"}.get(k, k): v
        for k, v in EVERY_SEARCH_ARGUMENT.items() if k not in top_level}


def test_every_published_schema_says_it_is_closed(server: FastMCP) -> None:
    """A client that reads the schema can tell before it calls, and can tell
    this server from an older one that dropped the argument."""
    for tool in asyncio.run(server.list_tools()):
        assert tool.inputSchema["additionalProperties"] is False, tool.name


def test_an_unknown_tool_is_still_reported_as_one(server: FastMCP) -> None:
    with pytest.raises(ToolError, match="Unknown tool: nope"):
        _call(server, "nope", {"bogus": 1})


def test_the_authorization_server_build_refuses_too(db_dsn: str) -> None:
    """`build_mcp_server` constructs the server in two places, one per mode."""
    config = McpConfig(enabled=True, authorization_server_enabled=True)
    pool = ConnectionPool(db_dsn, min_size=1, max_size=2, open=True)
    try:
        provider = build_as_provider(pool, config=config, signing_key=b"x" * 32,
                                     consent_path="/oauth/consent")
        server = build_mcp_server(pool, searcher=None, config=config,
                                  auth_server_provider=provider)
        with pytest.raises(ToolError, match="list_accounts: unknown argument 'bogus'"):
            _call(server, "list_accounts", {"bogus": 1})
    finally:
        pool.close()
