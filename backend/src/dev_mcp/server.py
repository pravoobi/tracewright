"""`qa mcp` stdio server. Run as `uv run python -m backend.src.cli mcp`."""
from __future__ import annotations

import json
import sys
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from backend.src.dev_mcp.config import ConfigError, DevMcpConfig
from backend.src.dev_mcp.tools import MAX_LIST, TOOL_NAMES, DevTools
from backend.src.qa_tools.tools import ToolRejected

SERVER_NAME = "tracewright"


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


_S = {"type": "string"}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_LIST}
_DIM = {"type": "integer", "minimum": 320, "maximum": 3840}

TOOL_SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    "list_requirements": (
        "List approved requirement chunks for this tenant (logical_id, display ref, 200-char summary).",
        _obj({"chunk_type": {**_S, "description": "e.g. acceptance_criterion, business_rule"}, "limit": _LIMIT}),
    ),
    "get_requirement": ("Read the full text of one approved requirement by logical_id (REQ-xxxxxx).",
                        _obj({"logical_id": _S}, ["logical_id"])),
    "get_test_plan": ("List the test cards (id, title, priority, approval status, source tiers).",
                      _obj({"approval_status": _S, "limit": _LIMIT})),
    "run_tests": (
        "Run the committed Playwright specs locally (deterministic, no model). Optionally one test card id "
        "and a named environment. Returns counts and the failing tests with short errors.",
        _obj({"test_id": {**_S, "description": "e.g. TC-DISCOUNT-001"}, "environment": _S}),
    ),
    "explore_page": ("Open a same-origin page of the configured environment and return its accessibility snapshot.",
                     _obj({"url": _S}, ["url"])),
    "verify_locator": (
        "Check that a locator resolves to exactly one element on the current page.",
        _obj({"description": _S, "role": _S, "name": _S, "testid": _S, "css": _S}, ["description"]),
    ),
    "resize_viewport": ("Resize the browser viewport used by explore_page and verify_locator.",
                        _obj({"width": _DIM, "height": _DIM}, ["width", "height"])),
    "propose_heal": ("Propose a fix for a failing test. Not implemented yet (planned for v2); applies nothing.",
                     _obj({"test_id": _S})),
}
assert tuple(TOOL_SPECS) == TOOL_NAMES


def build_server(tools: DevTools) -> Server:
    server: Server = Server(SERVER_NAME)

    @server.list_tools()
    async def _list() -> list[types.Tool]:
        return [types.Tool(name=n, description=d, inputSchema=s) for n, (d, s) in TOOL_SPECS.items()]

    @server.call_tool()
    async def _call(name: str, arguments: dict[str, Any] | None) -> list[types.TextContent]:
        try:
            result = await tools.call(name, arguments or {})
        except ToolRejected as e:
            raise ValueError(str(e)) from None  # the SDK turns this into isError=true
        return [types.TextContent(type="text", text=json.dumps(result))]

    return server


async def main() -> None:
    try:
        config = DevMcpConfig.from_env()
    except ConfigError as e:
        print(f"qa mcp: {e}", file=sys.stderr)
        raise SystemExit(2) from None
    tools = DevTools(config)
    server = build_server(tools)
    try:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        await tools.close()
