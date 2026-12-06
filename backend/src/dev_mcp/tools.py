"""Developer tools: plain async methods, independent of the MCP transport.

Reads are tenant-scoped (the tenant comes from config, never from an argument). Nothing here
writes to the repo or applies a patch. The live-page tools delegate to qa-tools' QaTools so
they inherit its guards (same origin only, role/testid/css verification, no destructive clicks)."""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from backend.src.dev_mcp import runs
from backend.src.dev_mcp.config import DevMcpConfig
from backend.src.dev_mcp.data import DbData
from backend.src.qa_tools.config import QaToolsConfig
from backend.src.qa_tools.tools import QaTools, ToolRejected

TOOL_NAMES = (
    "list_requirements", "get_requirement", "get_test_plan", "run_tests",
    "explore_page", "verify_locator", "resize_viewport", "propose_heal",
)
MAX_LIST = 100
VIEWPORT_MIN, VIEWPORT_MAX = 320, 3840


class DevTools:
    def __init__(self, config: DevMcpConfig, data: Any = None, qa: QaTools | None = None) -> None:
        self.config = config
        self.data = data or DbData()
        self._tmp = tempfile.TemporaryDirectory(prefix="qa-mcp-")
        self.qa = qa or QaTools(QaToolsConfig(
            step="plan", run_dir=Path(self._tmp.name), tenant_id=config.tenant_id,
            environment_id=config.environment_id, base_url=config.base_url,
        ))

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        handler = getattr(self, name, None) if name in TOOL_NAMES else None
        if handler is None:
            raise ToolRejected(f"unknown tool {name!r}")
        try:
            return await handler(**args)
        except TypeError as e:
            raise ToolRejected(f"bad arguments for {name}: {e}") from e
        except runs.RunRejected as e:
            raise ToolRejected(str(e)) from e

    @staticmethod
    def _limit(limit: Any) -> int:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIST:
            raise ToolRejected(f"limit must be an integer from 1 to {MAX_LIST}")
        return limit

    async def list_requirements(self, chunk_type: str | None = None, limit: int = 50) -> dict[str, Any]:
        rows = await self.data.list_requirements(self.config.tenant_id, chunk_type, self._limit(limit))
        return {"requirements": rows, "count": len(rows)}

    async def get_requirement(self, logical_id: str) -> dict[str, Any]:
        return await self.qa.read_requirement(logical_id)

    async def get_test_plan(self, approval_status: str | None = None, limit: int = 50) -> dict[str, Any]:
        rows = await self.data.list_cards(self.config.tenant_id, approval_status, self._limit(limit))
        return {"cards": rows, "count": len(rows)}

    async def run_tests(self, test_id: str | None = None, environment: str | None = None) -> dict[str, Any]:
        runs.build_argv(self.config, test_id)  # validate before touching the database
        base_url = None
        if environment is not None:
            found = await self.data.environment_url(self.config.tenant_id, environment)
            if found is False:
                raise ToolRejected(f"no environment named {environment!r} for this tenant")
            if not found:
                raise ToolRejected(f"environment {environment!r} has no URL")
            base_url = str(found)
        return await runs.run_tests(self.config, test_id, base_url)

    async def explore_page(self, url: str) -> dict[str, Any]:
        opened = await self.qa.call("open_page", {"url": url})
        snap = await self.qa.call("snapshot_a11y", {})
        return {**opened, "snapshot": snap["snapshot"]}

    async def verify_locator(self, description: str, **target: Any) -> dict[str, Any]:
        return await self.qa.call("verify_locator", {"description": description, **target})

    async def resize_viewport(self, width: int, height: int) -> dict[str, Any]:
        for v in (width, height):
            if isinstance(v, bool) or not isinstance(v, int) or not VIEWPORT_MIN <= v <= VIEWPORT_MAX:
                raise ToolRejected(f"width and height must be integers from {VIEWPORT_MIN} to {VIEWPORT_MAX}")
        from backend.src.qa_tools.browser import BrowserNotConfigured

        try:
            page = await self.qa.browser.page()
        except BrowserNotConfigured as e:
            raise ToolRejected(str(e)) from e
        await page.set_viewport_size({"width": width, "height": height})
        return {"width": width, "height": height}

    async def propose_heal(self, **_: Any) -> dict[str, Any]:
        # The healer is a v2 feature (healer._apply_fix is a stub). Listed so clients see the
        # intended surface; it proposes nothing and applies nothing.
        return {"status": "not_implemented",
                "message": "Heal proposals are not implemented yet; the Healer is planned for v2."}

    async def close(self) -> None:
        await self.qa.close()
        self._tmp.cleanup()
