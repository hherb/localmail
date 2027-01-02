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

#: A value for every argument each tool publishes. Each differs from its
#: parameter's default, so one that is dropped on the way is noticed.
EVERY_ARGUMENT: dict[str, dict[str, Any]] = {
    "search": {
        "query": "invoice", "sort": "date", "sort_order": "asc", "limit": 7,
        "cursor": "c", "account_ids": ["1"], "folder_ids": ["2"],
        "date_from": "2026-01-01", "date_to": "2026-02-01", "from_addr": "a",
        "to": "b", "subject": "s", "attachment_name": "n", "has_attachment": True,
        "lang": "en", "from_me": False, "not_from": "c", "not_to": ["d"],
        "not_subject": "e", "not_attachment_name": "f", "not_lang": "de",
        "smart": True,
    },
    "get_message": {"message_id": "7", "headers": "full"},
    "get_attachment": {"sha256": "ab", "mode": "metadata"},
    "list_messages": {"account_ids": ["1"], "folder_ids": ["2"], "limit": 7,
                      "cursor": "c"},
    "list_accounts": {},
}

_SEARCH_TOP_LEVEL = {"query", "sort", "sort_order", "limit", "cursor", "smart"}

#: What each tool's body must be handed for the call above.
REACHES_THE_BODY: dict[str, dict[str, Any]] = {
    "search": {
        **{k: EVERY_ARGUMENT["search"][k] for k in _SEARCH_TOP_LEVEL},
        "filters": {{"from_addr": "from"}.get(k, k): v
                    for k, v in EVERY_ARGUMENT["search"].items()
                    if k not in _SEARCH_TOP_LEVEL},
    },
    "get_message": {"message_id": 7, "headers": "full"},
    "get_attachment": {"sha256": "ab", "mode": "metadata"},
    "list_messages": {"account_ids": [1], "folder_ids": [2], "limit": 7,
                      "cursor": "c"},
    "list_accounts": {},
}

#: What each stubbed body answers; the SDK validates `search`'s output.
_BODY_ANSWERS: dict[str, Any] = {
    "search": empty_search_response, "get_message": dict,
    "get_attachment": dict, "list_messages": dict, "list_accounts": list,
}


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    """The keyword arguments that reached a tool's body, by tool; empty when
    the call was refused."""
    recorded: dict[str, dict[str, Any]] = {}

    def _stub(tool: str) -> Any:
        def _record(*_conn: Any, **kwargs: Any) -> Any:
            recorded[tool] = kwargs
            return _BODY_ANSWERS[tool]()
        return _record

    for tool in _BODY_ANSWERS:
        monkeypatch.setattr(server_mod.tools, f"tool_{tool}", _stub(tool))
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


def _schemas(server: FastMCP) -> dict[str, dict[str, Any]]:
    return {t.name: t.inputSchema for t in asyncio.run(server.list_tools())}


def test_the_calls_below_cover_every_tool(server: FastMCP) -> None:
    assert EVERY_ARGUMENT.keys() == _schemas(server).keys()


@pytest.mark.parametrize("tool", EVERY_ARGUMENT)
def test_every_tool_refuses_an_unknown_argument_by_name(
    server: FastMCP, seen: dict[str, Any], tool: str,
) -> None:
    with pytest.raises(ToolError, match=f"{tool}: unknown argument 'bogus'"):
        _call(server, tool, {**EVERY_ARGUMENT[tool], "bogus": 1})
    assert seen == {}


@pytest.mark.parametrize("tool", EVERY_ARGUMENT)
def test_every_tool_still_takes_every_argument_it_publishes(
    server: FastMCP, seen: dict[str, Any], tool: str,
) -> None:
    assert EVERY_ARGUMENT[tool].keys() == _schemas(server)[tool]["properties"].keys()
    _call(server, tool, EVERY_ARGUMENT[tool])
    assert {k: seen[tool][k] for k in REACHES_THE_BODY[tool]} == REACHES_THE_BODY[tool]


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


def test_an_argument_of_another_tool_is_refused(
    server: FastMCP, seen: dict[str, Any],
) -> None:
    """Each tool is held to its own schema, not to every tool's."""
    with pytest.raises(ToolError, match="list_messages: unknown argument 'query'"):
        _call(server, "list_messages", {"query": "invoice"})
    assert seen == {}


def test_every_published_schema_says_it_is_closed(server: FastMCP) -> None:
    """A client that reads the schema can tell before it calls, and can tell
    this server from an older one that dropped the argument."""
    for tool, schema in _schemas(server).items():
        assert schema["additionalProperties"] is False, tool


def _takes_an_object(schema: Any) -> bool:
    if isinstance(schema, dict):
        return (schema.get("type") == "object" or "$ref" in schema
                or any(_takes_an_object(v) for v in schema.values()))
    return isinstance(schema, list) and any(_takes_an_object(v) for v in schema)


def test_no_tool_takes_an_object_as_an_argument(server: FastMCP) -> None:
    """The refusal reads top-level names. Inside an object-valued argument the
    SDK would still drop an unknown key, which is #368 one level down: teach
    `StrictFastMCP` to close nested schemas before adding such a parameter."""
    assert _takes_an_object({"a": {"anyOf": [{"$ref": "#/$defs/Inner"}]}})
    for tool, schema in _schemas(server).items():
        assert not _takes_an_object(schema["properties"]), tool


def test_an_unknown_tool_is_still_reported_as_one(server: FastMCP) -> None:
    with pytest.raises(ToolError, match="Unknown tool: nope"):
        _call(server, "nope", {"bogus": 1})


def test_a_tool_the_server_does_not_publish_cannot_be_called(
    server: FastMCP, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a published schema there is nothing to hold the call to, so it
    is refused instead of run unchecked."""
    async def _publishes_nothing(self: FastMCP) -> list[Any]:
        return []

    monkeypatch.setattr(FastMCP, "list_tools", _publishes_nothing)
    with pytest.raises(ToolError, match="Unknown tool: list_accounts"):
        _call(server, "list_accounts", {})
    assert seen == {}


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
