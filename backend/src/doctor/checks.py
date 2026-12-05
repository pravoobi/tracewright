"""The `qa doctor` checks. Each returns CheckResult(s); none makes a model call."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from backend.src.authoring import router
from backend.src.authoring.acp.backend import AcpBackend, detect_auth_mode
from backend.src.doctor.types import CheckResult, DoctorContext

MIN_NODE_MAJOR = 20
_FEATURES = ("plan", "generate", "heal")


def _ok(id: str, title: str, message: str) -> CheckResult:
    return CheckResult(id, title, "pass", message)


def _bad(id: str, title: str, message: str, fix: str, status: str = "fail") -> CheckResult:
    return CheckResult(id, title, status, message, fix)  # type: ignore[arg-type]


# -- environment ---------------------------------------------------------------

def _node_version() -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def check_node(ctx: DoctorContext) -> CheckResult:
    title = "Node.js"
    version = _node_version()
    if not version:
        return _bad("node", title, "node was not found on PATH", f"Install Node {MIN_NODE_MAJOR} LTS or newer")
    try:
        major = int(version.lstrip("v").split(".")[0])
    except ValueError:
        return _bad("node", title, f"could not parse the Node version {version!r}", "Reinstall Node")
    if major < MIN_NODE_MAJOR:
        return _bad("node", title, f"{version} is older than {MIN_NODE_MAJOR}", f"Install Node {MIN_NODE_MAJOR} LTS or newer")
    return _ok("node", title, version)


def check_scaffold(ctx: DoctorContext) -> CheckResult:
    title = "test-scaffold dependencies"
    bin_dir = ctx.repo_root / "test-scaffold" / "node_modules" / ".bin"
    missing = [t for t in ("playwright", "tsc") if not (bin_dir / t).exists() and not (bin_dir / f"{t}.cmd").exists()]
    if missing:
        return _bad("scaffold", title, f"{', '.join(missing)} not installed in test-scaffold",
                    "cd test-scaffold && pnpm install")
    return _ok("scaffold", title, "Playwright and tsc are installed")


def _chromium_path() -> str | None:
    """Executable path of the Chromium that qa-tools verifies locators with, if downloaded."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        path = p.chromium.executable_path
    return path if path and Path(path).exists() else None


async def check_browsers(ctx: DoctorContext) -> CheckResult:
    title = "Playwright browsers"
    try:
        path = await asyncio.to_thread(_chromium_path)
    except Exception as e:  # playwright missing or its driver broken
        return _bad("browsers", title, f"Playwright could not start: {str(e)[:150]}", "uv sync, then: uv run playwright install chromium")
    if not path:
        return _bad("browsers", title, "Chromium is not downloaded", "uv run playwright install chromium")
    return _ok("browsers", title, "Chromium is installed")


# -- configuration --------------------------------------------------------------

def check_config(ctx: DoctorContext) -> CheckResult:
    title = "Configuration"
    if ctx.config_error:
        return _bad("config", title, ctx.config_error, "Fix the variable named above in the environment or .env")
    return _ok("config", title, "settings parse")


def check_routing(ctx: DoctorContext) -> list[CheckResult]:
    title = "Backend routing"
    problems = [r for f in _FEATURES if (r := router.unavailable_reason(f, ctx.routing.get(f, "api")))]  # type: ignore[arg-type]
    if problems:
        return [_bad("routing", title, " ".join(problems),
                     "Set AUTHORING_*_BACKEND to 'api' or 'acp' (heal supports only 'api')")]
    desc = ", ".join(f"{f}={ctx.routing.get(f, 'api')}" for f in _FEATURES)
    return [_ok("routing", title, desc)]


# -- auth -----------------------------------------------------------------------

_DEPLOY_FIX = (
    "Set an API key (AUTHORING_ACP_PASS_API_KEY_TO_AGENT=true with ANTHROPIC_API_KEY), or "
    "CLAUDE_CODE_USE_BEDROCK=1 / CLAUDE_CODE_USE_VERTEX=1. Never run a team server on one person's subscription."
)


def check_auth_mode(ctx: DoctorContext) -> list[CheckResult]:
    """Auth mode as the AGENT will see it (its child env), plus the server-mode rule."""
    title = "Agent auth mode"
    if not ctx.acp_routed:
        return [_ok("auth_mode", title, "no step is routed to acp; not applicable")]
    mode = detect_auth_mode(AcpBackend(ctx.acp, argv=ctx.agent_argv).child_env())
    out: list[CheckResult] = []
    if ctx.authoring.deployment == "server" and mode == "local_user_cli":
        out.append(_bad("auth_mode", title,
                        "deployment=server but the agent would use a local user login (local_user_cli)", _DEPLOY_FIX))
    else:
        out.append(_ok("auth_mode", title, f"{mode} (deployment={ctx.authoring.deployment})"))

    key_in_env = bool(os.environ.get("ANTHROPIC_API_KEY"))
    passes = ctx.acp.pass_api_key_to_agent
    expects_plan = ctx.authoring.deployment == "local" and not passes
    kt = "API key vs Claude plan"
    if key_in_env and passes and ctx.authoring.deployment == "local":
        out.append(_bad("api_key", kt,
                        "ANTHROPIC_API_KEY will be passed to the agent: it bills the API key, not your Claude plan",
                        "Unset AUTHORING_ACP_PASS_API_KEY_TO_AGENT to use your own Claude Code login", "warn"))
    elif passes and not key_in_env:
        out.append(_bad("api_key", kt,
                        "AUTHORING_ACP_PASS_API_KEY_TO_AGENT is on but ANTHROPIC_API_KEY is not set; "
                        "the agent falls back to a local login",
                        "Set ANTHROPIC_API_KEY, or turn the flag off", "warn"))
    elif key_in_env and expects_plan:
        out.append(_ok("api_key", kt, "ANTHROPIC_API_KEY is set for the API backend and is withheld from the agent"))
    else:
        out.append(_ok("api_key", kt, "consistent"))
    return out


# -- qa-tools server ------------------------------------------------------------

async def check_qa_tools_server(ctx: DoctorContext) -> CheckResult:
    title = "qa-tools MCP server"
    if not ctx.acp_routed:
        return _ok("qa_tools", title, "no step is routed to acp; not checked")
    from backend.src.qa_tools.tools import TOOL_NAMES
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    run_dir = tempfile.mkdtemp(prefix="doctor-qa-tools-")
    env = {**os.environ, "QA_TOOLS_STEP": "plan", "QA_TOOLS_RUN_DIR": run_dir, "QA_TOOLS_TENANT_ID": "doctor"}
    params = StdioServerParameters(
        command=ctx.acp.qa_tools_python or sys.executable,
        args=["-m", "backend.src.qa_tools.server"], env=env, cwd=str(ctx.repo_root),
    )
    try:
        async def probe() -> tuple[str, ...]:
            async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
                await s.initialize()
                return tuple(t.name for t in (await s.list_tools()).tools)

        tools = await asyncio.wait_for(probe(), ctx.timeout_s)
    except Exception as e:
        return _bad("qa_tools", title, f"the server did not start or answer: {str(e)[:150] or type(e).__name__}",
                    "Run: uv run python -m backend.src.qa_tools.server (needs QA_TOOLS_STEP and QA_TOOLS_RUN_DIR) and read the error")
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
    if tools != TOOL_NAMES:
        return _bad("qa_tools", title, f"unexpected tool set: {', '.join(tools)}", "Reinstall; the tool allowlist is fixed")
    return _ok("qa_tools", title, f"{len(tools)} tools: {', '.join(tools)}")
