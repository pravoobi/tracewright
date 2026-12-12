"""Live-app browser for the verification tools.

One lazily launched Chromium per server process, loaded with the environment's
decrypted storage state and confined to the environment's origin
(restrict_to_origin). The storage state lives only in this process's memory; no
tool returns it, and cookies are never part of any tool result."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from backend.src.agents.generator.app_model import _origin, restrict_to_origin


class BrowserNotConfigured(Exception):
    pass


class BrowserSession:
    def __init__(
        self,
        base_url: str | None,
        tenant_id: str | None,
        environment_id: str | None,
        load_session: Callable[[str, str], dict] | None = None,
        storage_state_path: Path | None = None,
    ) -> None:
        self.base_url = base_url
        self._tenant_id = tenant_id
        self._environment_id = environment_id
        self._load_session = load_session
        self._storage_state_path = storage_state_path  # eval only; see QaToolsConfig
        self._pw: Any = None
        self._browser: Any = None
        self._page: Any = None

    def url_ok(self, url: str) -> bool:
        return bool(self.base_url) and _origin(url) == _origin(self.base_url)  # type: ignore[arg-type]

    async def page(self) -> Any:
        if self._page is not None:
            return self._page
        if not (self.base_url and (self._storage_state_path or (self._tenant_id and self._environment_id))):
            raise BrowserNotConfigured(
                "the live-app tools are not configured for this run (no environment)"
            )
        from playwright.async_api import async_playwright

        if self._storage_state_path:
            state = json.loads(self._storage_state_path.read_text(encoding="utf-8"))
        else:
            load = self._load_session
            if load is None:
                from backend.src.auth_capture.sessions import load_session as load  # noqa: PLW0127
            state = load(self._tenant_id, self._environment_id)
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=True)
        context = await self._browser.new_context(storage_state=state)
        del state
        await restrict_to_origin(context, self.base_url)
        self._page = await context.new_page()
        return self._page

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.close()
        if self._pw is not None:
            await self._pw.stop()
        self._browser = self._pw = self._page = None
