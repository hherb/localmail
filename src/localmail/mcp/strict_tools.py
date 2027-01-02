# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Horst Herb

"""A FastMCP server whose tools refuse an argument they do not declare (#368).

The SDK validates arguments with a pydantic model that ignores extra ones, so a
misspelled filter was dropped and the agent got unfiltered results as if they
were filtered. As of 1.30.0 the SDK has no option for this.

Only the SDK's public ``call_tool`` and ``list_tools`` are overridden; both are
what it registers as its protocol handlers. ``tests/test_mcp_integration.py``
reads the list and makes the calls over the wire, so an SDK that stops using
either fails a test.

Top-level names only. Inside an object-valued argument the SDK would still
drop an unknown key; no tool takes one, and
``test_no_tool_takes_an_object_as_an_argument`` fails when one does.
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ContentBlock, Tool

from localmail.unknown_names import unknown_names_error


class StrictFastMCP(FastMCP):
    """FastMCP that refuses undeclared tool arguments and says so in each schema."""

    async def list_tools(self) -> list[Tool]:
        """The SDK's tool list, each input schema marked as closed."""
        return [
            tool.model_copy(update={
                "inputSchema": {**tool.inputSchema, "additionalProperties": False}})
            for tool in await super().list_tools()
        ]

    async def call_tool(
        self, name: str, arguments: dict[str, Any],
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        """Call a tool, or raise `ToolError` naming what it does not declare.

        A tool is held to the schema it publishes, so the two cannot disagree.
        One that is not published has no schema to be held to and is refused
        as unknown, in the SDK's words.
        """
        published = {tool.name: tool for tool in await self.list_tools()}
        if name not in published:
            raise ToolError(f"Unknown tool: {name}")
        error = unknown_names_error(
            arguments, supported=published[name].inputSchema.get("properties", {}),
            noun="argument")
        if error is not None:
            raise ToolError(f"{name}: {error}")
        return await super().call_tool(name, arguments)
