"""ACP agent preflight for `qa doctor`: spawn, initialize, open a session with qa-tools,
check login and the MCP tool set. Makes NO model call (verified against adapter 0.114.0,
see spikes/acp/SPIKES.md):

  * login: the `auth/status` request (the adapter probes `claude auth status`)
  * tools: the adapter's local `/mcp` command, which is answered by the adapter itself
    (0 tokens) with each MCP server's state and tool count. `/mcp` is Claude-adapter
    specific, so it is only sent to that adapter; another agent would treat it as a prompt.

What this cannot show: that built-in tools (Write/Bash) are gone. That needs a model, so it is
covered by the session/new contract test (tools: [] + strict-mcp-config) instead.
"""
from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from backend.src.authoring.acp import protocol
from backend.src.authoring.acp.backend import AcpBackend, detect_auth_mode
from backend.src.authoring.acp.errors import AcpProcessExited, AcpRpcError
from backend.src.doctor.types import CheckResult, DoctorContext
from backend.src.qa_tools.tools import TOOL_NAMES

CLAUDE_ADAPTER = "@agentclientprotocol/claude-agent-acp"
_CONNECTED = re.compile(r"^\s*-\s*`([^`]+)`:\s*(\d+)\s+tools?\b", re.M)
_FAILED = re.compile(r"^\s*-\s*`([^`]+)`:\s*(?!\d+\s+tools?\b)(.+)$", re.M)

T_AGENT, T_AUTH, T_TOOLS = "ACP agent", "Agent login", "Agent MCP tools"


def parse_mcp_status(text: str) -> tuple[dict[str, int], dict[str, str]]:
    """({server: tool_count} connected, {server: reason} not connected) from the /mcp text."""
    connected = {m.group(1): int(m.group(2)) for m in _CONNECTED.finditer(text)}
    failed = {m.group(1): m.group(2).strip() for m in _FAILED.finditer(text) if m.group(1) not in connected}
    return connected, failed


def _fail(id: str, title: str, msg: str, fix: str) -> CheckResult:
    return CheckResult(id, title, "fail", msg, fix)


async def check_acp_agent(ctx: DoctorContext) -> list[CheckResult]:
    if not ctx.acp_routed:
        return [CheckResult("acp_agent", T_AGENT, "pass", "no step is routed to acp; not checked")]
    backend = AcpBackend(ctx.acp, argv=ctx.agent_argv)
    work = Path(tempfile.mkdtemp(prefix="doctor-acp-"))
    chunks: list[str] = []

    async def on_request(method: str, params: dict[str, Any]) -> Any:
        if method == "session/request_permission":  # nothing should ask; deny if it does
            return protocol.permission_reply(params, allow=False)
        raise protocol.MethodNotFound()

    def on_notification(method: str, params: dict[str, Any]) -> None:
        update = params.get("update") or {}
        if method == "session/update" and update.get("sessionUpdate") == "agent_message_chunk":
            text = (update.get("content") or {}).get("text")
            if isinstance(text, str):
                chunks.append(text)

    conn = protocol.AcpConnection(
        backend.agent_argv(), transcript_path=work / "transcript.jsonl", on_request=on_request,
        on_notification=on_notification, env=backend.child_env(), cwd=str(work),
    )
    results: list[CheckResult] = []
    try:
        try:
            await asyncio.wait_for(conn.start(), ctx.timeout_s)
            init = await asyncio.wait_for(protocol.initialize(conn), ctx.timeout_s)
        except FileNotFoundError as e:
            return [_fail("acp_agent", T_AGENT, f"could not launch the agent command: {e}",
                          "Install Node (npx), or set AUTHORING_ACP_AGENT_COMMAND / AUTHORING_ACP_AGENT_ARGS")]
        except (TimeoutError, AcpProcessExited, AcpRpcError, OSError) as e:
            tail = " | ".join(list(conn.stderr_tail)[-2:])
            return [_fail("acp_agent", T_AGENT, f"the agent did not answer initialize: {str(e)[:150] or 'timed out'} {tail}".strip(),
                          "Run the agent command by hand; for the pinned adapter npx must be able to download it")]

        info = init.get("agentInfo") or {}
        name, version = str(info.get("name") or ""), str(info.get("version") or "")
        pin = backend.pin()
        label = f"{name or 'agent'} {version or '?'}".strip()
        if pin and version and (name, version) != pin and name == pin[0]:
            results.append(CheckResult("acp_agent", T_AGENT, "warn", f"{label} is running, but {pin[0]}@{pin[1]} is pinned",
                                       "Update AUTHORING_ACP_AGENT_ARGS or re-verify the adapter (tool restriction depends on its options)"))
        else:
            results.append(CheckResult("acp_agent", T_AGENT, "pass", f"{label} started and answered initialize"))

        qa_env = {"QA_TOOLS_STEP": "plan", "QA_TOOLS_RUN_DIR": str(work), "QA_TOOLS_TENANT_ID": "doctor"}
        entry = backend.qa_tools_entry(qa_env)
        try:
            session = await asyncio.wait_for(
                conn.request("session/new", protocol.new_session_params(str(work), [entry])), ctx.timeout_s)
            sid = session["sessionId"]
            await asyncio.wait_for(conn.request("session/set_mode", {"sessionId": sid, "modeId": "default"}), ctx.timeout_s)
        except Exception as e:
            results.append(_fail("acp_tools", T_TOOLS, f"could not open a session with qa-tools: {str(e)[:150]}",
                                 "Run `qa doctor` output for the qa-tools check; the agent could not start the server"))
            return results

        results.append(await _check_login(conn, init, backend))
        results.append(await _check_tools(conn, sid, name, chunks, ctx.timeout_s))
        return results
    finally:
        await conn.close()
        shutil.rmtree(work, ignore_errors=True)


async def _check_login(conn: protocol.AcpConnection, init: dict[str, Any], backend: AcpBackend) -> CheckResult:
    mode = detect_auth_mode(backend.child_env())
    caps = (init.get("agentCapabilities") or {}).get("auth") or {}
    if "status" not in caps:
        return CheckResult("acp_auth", T_AUTH, "warn", f"the agent cannot report login status without a prompt (auth mode: {mode})",
                           "Run one real step to confirm the login")
    try:
        res = await asyncio.wait_for(conn.request("auth/status", {}), 30)
    except Exception as e:
        return CheckResult("acp_auth", T_AUTH, "warn", f"auth/status failed: {str(e)[:120]}", "Run `claude auth status`")
    state = str((res or {}).get("state") or "unknown")
    # Deliberately not echoing account email/organization from the response.
    if mode != "local_user_cli":
        # With an API key / Bedrock / Vertex the adapter's own login probe is not the credential used.
        return CheckResult("acp_auth", T_AUTH, "pass", f"auth mode {mode}; the agent's local login is {state} and is not used")
    if state != "authenticated":
        return _fail("acp_auth", T_AUTH, f"the agent's local Claude Code login is {state}", 'Run "claude" and log in')
    return CheckResult("acp_auth", T_AUTH, "pass", "local Claude Code login is authenticated")


async def _check_tools(conn: protocol.AcpConnection, sid: str, agent_name: str, chunks: list[str], timeout_s: float) -> CheckResult:
    if agent_name != CLAUDE_ADAPTER:
        return CheckResult("acp_tools", T_TOOLS, "warn", f"cannot list MCP tools without a model call for agent {agent_name or 'unknown'}",
                           "Only the pinned Claude adapter supports the no-cost /mcp check")
    try:
        res = await asyncio.wait_for(protocol.prompt(conn, sid, "/mcp"), timeout_s)
    except Exception as e:
        return CheckResult("acp_tools", T_TOOLS, "warn", f"/mcp did not complete: {str(e)[:120]}", "Update the adapter or run a real step")
    tokens = ((res.get("usage") or {}).get("totalTokens")) or 0
    if tokens:  # the adapter sent this to the model: stop relying on it
        return CheckResult("acp_tools", T_TOOLS, "warn", f"/mcp used {tokens} tokens; the adapter no longer answers it locally",
                           "Re-verify this check against the adapter version")
    connected, failed = parse_mcp_status("".join(chunks))
    if not connected and not failed:
        return CheckResult("acp_tools", T_TOOLS, "warn", "the agent returned no MCP server status", "Re-verify this check against the adapter version")
    if "qa-tools" not in connected:
        why = failed.get("qa-tools", "not listed")
        return _fail("acp_tools", T_TOOLS, f"qa-tools is not connected inside the agent: {why}", "Fix the qa-tools check first")
    extra = sorted((set(connected) | set(failed)) - {"qa-tools"})
    if extra:
        return _fail("acp_tools", T_TOOLS, f"other MCP servers are visible to the agent: {', '.join(extra)}",
                     "strict-mcp-config is not taking effect; do not run authoring until fixed")
    if connected["qa-tools"] != len(TOOL_NAMES):
        return _fail("acp_tools", T_TOOLS, f"qa-tools exposes {connected['qa-tools']} tools, expected {len(TOOL_NAMES)}",
                     "The tool allowlist drifted; check the qa-tools server")
    return CheckResult("acp_tools", T_TOOLS, "pass",
                       f"qa-tools connected with {len(TOOL_NAMES)} tools and no other MCP server is visible "
                       "(built-in tool removal is covered by the session/new contract test, not checkable without a model)")
