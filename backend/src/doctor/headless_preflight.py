"""Preflight for HeadlessClaudeBackend: no model call.

  * `claude --version` against the pinned minimum
  * `claude auth status --json` for the local login (only meaningful in local_user_cli mode)

Not checkable without a model: that `--tools ""` / `--strict-mcp-config` took effect. That is
covered by the command-contract test, and at run time by the init-event guard, which stops a
run whose session shows any tool or MCP server beyond qa-tools."""
from __future__ import annotations

import asyncio
import json

from backend.src.authoring.agent_common import detect_auth_mode
from backend.src.authoring.headless import stream
from backend.src.authoring.headless.backend import HeadlessClaudeBackend
from backend.src.doctor.types import CheckResult, DoctorContext

T_CLI, T_LOGIN = "Claude Code CLI", "Claude Code login"


async def check_headless(ctx: DoctorContext) -> list[CheckResult]:
    if not ctx.headless_routed:
        return [CheckResult("headless_cli", T_CLI, "pass", "no step is routed to headless-claude; not checked")]
    backend = HeadlessClaudeBackend(ctx.headless, argv=ctx.headless_argv)
    version = await backend.cli_version()
    have, need = stream.parse_version(version), stream.parse_version(ctx.headless.min_cli_version)
    if have is None:
        return [CheckResult("headless_cli", T_CLI, "fail", f"could not run `{ctx.headless.command} --version`",
                            "Install Claude Code and make sure `claude` is on PATH, or set AUTHORING_HEADLESS_COMMAND")]
    if need and have < need:
        return [CheckResult("headless_cli", T_CLI, "fail", f"{version} is older than the required {ctx.headless.min_cli_version}",
                            "claude update")]
    return [CheckResult("headless_cli", T_CLI, "pass", f"claude {version}"), await _login(ctx, backend)]


async def _login(ctx: DoctorContext, backend: HeadlessClaudeBackend) -> CheckResult:
    mode = detect_auth_mode(backend.child_env())
    if mode != "local_user_cli":
        return CheckResult("headless_auth", T_LOGIN, "pass", f"auth mode {mode}; the local login is not used")
    try:
        proc = await asyncio.create_subprocess_exec(
            *backend.cli_argv(), "auth", "status", "--json", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=backend.child_env(),
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 30)
        data = json.loads(out.decode("utf-8", "replace"))
    except (TimeoutError, OSError, ValueError):
        return CheckResult("headless_auth", T_LOGIN, "warn", "could not read `claude auth status --json`", 'Run "claude auth status"')
    # Only the flag is read: the response also carries the account email and organization.
    if data.get("loggedIn") is True:
        return CheckResult("headless_auth", T_LOGIN, "pass", "local Claude Code login is authenticated")
    return CheckResult("headless_auth", T_LOGIN, "fail", "Claude Code is not logged in", 'Run "claude" and log in')
