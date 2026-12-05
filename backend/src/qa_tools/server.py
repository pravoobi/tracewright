"""qa-tools stdio MCP server. Run as `python -m backend.src.qa_tools.server`.

Configured only through QA_TOOLS_* environment variables (see config.py). Uses the
low-level MCP server so the advertised input schemas are exactly our pydantic
schemas and every invalid submission is counted by us, not pre-empted by the SDK.
"""
from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from backend.src.qa_tools.config import ConfigError, QaToolsConfig
from backend.src.qa_tools.schemas import HealSubmission, PlanSubmission, SpecSubmission
from backend.src.qa_tools.tools import TOOL_NAMES, QaTools, ToolRejected

SERVER_NAME = "qa-tools"


def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


_S = {"type": "string"}
_TARGET = {
    "role": {"type": "string", "description": "ARIA role, e.g. button, textbox, link"},
    "name": {"type": "string", "description": "accessible name of the element"},
    "testid": {"type": "string", "description": "data-testid value"},
}

TOOL_SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    "open_page": (
        "Open a page of the environment under test (same origin only).",
        _obj({"url": _S}, ["url"]),
    ),
    "snapshot_a11y": (
        "Accessibility snapshot of the current page, plus data-testid elements.",
        _obj({}, []),
    ),
    "verify_locator": (
        "Check that a locator resolves to exactly one element on the current page. Tries role, "
        "then testid, then css. Returns the TypeScript locator to use only if verified is true.",
        _obj({"description": _S, **_TARGET, "css": {"type": "string"}}, ["description"]),
    ),
    "perform_action": (
        "Fill or click ONE element to reach a UI state. Destructive targets (pay, delete, "
        "sign out...) are refused; fill values must be plain text.",
        _obj({"action": {"type": "string", "enum": ["fill", "click"]}, **_TARGET, "value": _S}, ["action"]),
    ),
    "read_requirement": (
        "Read the full text of an approved requirement chunk by logical_id (REQ-xxxxxx).",
        _obj({"logical_id": _S}, ["logical_id"]),
    ),
    "submit_plan": (
        "Submit the finished test plan (plan steps only). Invalid input is returned as an "
        "error with a limited number of retries.",
        PlanSubmission.model_json_schema(),
    ),
    "submit_spec": (
        "Submit one finished Playwright spec (generate steps only). It is checked for unsafe "
        "code, unresolved imports and page-object members, and TypeScript errors.",
        SpecSubmission.model_json_schema(),
    ),
    "submit_heal": (
        "Submit a heal proposal (heal steps only). Provisional schema.",
        HealSubmission.model_json_schema(),
    ),
}
assert tuple(TOOL_SPECS) == TOOL_NAMES


def build_server(tools: QaTools) -> Server:
    server: Server = Server(SERVER_NAME)

    @server.list_tools()
    async def _list() -> list[types.Tool]:
        return [
            types.Tool(name=n, description=d, inputSchema=s) for n, (d, s) in TOOL_SPECS.items()
        ]

    # validate_input=False: submit_* validation (and its retry budget) is ours.
    @server.call_tool(validate_input=False)
    async def _call(name: str, arguments: dict[str, Any] | None) -> list[types.TextContent]:
        try:
            result = await tools.call(name, arguments or {})
        except ToolRejected as e:
            raise ValueError(str(e)) from None  # the SDK turns this into isError=true
        return [types.TextContent(type="text", text=json.dumps(result))]

    return server


async def main() -> None:
    try:
        config = QaToolsConfig.from_env()
    except ConfigError as e:
        print(f"qa-tools: {e}", file=sys.stderr)
        raise SystemExit(2) from None
    tools = QaTools(config)
    server = build_server(tools)
    try:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        await tools.close()


if __name__ == "__main__":
    asyncio.run(main())
