"""Configured through QA_MCP_* environment variables (set by the entry `qa init` writes).
Nothing here is a tool argument: a client cannot choose its tenant or scaffold."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from backend.src.authoring.agent_common import REPO_ROOT


class ConfigError(Exception):
    pass


def default_playwright_cmd(scaffold: Path) -> tuple[str, ...]:
    """node + Playwright's own cli.js: no npx, and no .cmd shim that would route arguments
    through cmd.exe on Windows."""
    return (shutil.which("node") or "node", str(scaffold / "node_modules" / "@playwright" / "test" / "cli.js"))


@dataclass(frozen=True)
class DevMcpConfig:
    tenant_id: str
    scaffold_dir: Path = REPO_ROOT / "test-scaffold"
    environment_id: str | None = None  # for the live-page tools (stored auth session)
    base_url: str | None = None
    storage_state_path: str | None = None  # passed through to run_tests
    run_timeout_s: float = 600.0
    playwright_cmd: tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        if not self.playwright_cmd:
            object.__setattr__(self, "playwright_cmd", default_playwright_cmd(self.scaffold_dir))

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "DevMcpConfig":
        env = dict(os.environ) if env is None else env
        tenant = env.get("QA_MCP_TENANT_ID", "")
        if not tenant:
            raise ConfigError("QA_MCP_TENANT_ID is required (qa init writes it into the client config)")
        try:
            timeout = float(env.get("QA_MCP_RUN_TIMEOUT_S", "600"))
        except ValueError as e:
            raise ConfigError("QA_MCP_RUN_TIMEOUT_S must be a number") from e
        scaffold = Path(env["QA_MCP_SCAFFOLD_DIR"]) if env.get("QA_MCP_SCAFFOLD_DIR") else REPO_ROOT / "test-scaffold"
        return cls(
            tenant_id=tenant, scaffold_dir=scaffold, environment_id=env.get("QA_MCP_ENVIRONMENT_ID") or None,
            base_url=env.get("QA_MCP_BASE_URL") or None, storage_state_path=env.get("QA_MCP_STORAGE_STATE_PATH") or None,
            run_timeout_s=timeout,
        )
