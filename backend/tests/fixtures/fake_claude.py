"""A scripted fake `claude -p` (no model). Emits the stream-json events recorded in
spikes/acp/logs/headless-*.jsonl and, when scripted, drives the REAL qa-tools server named in
its --mcp-config. Standalone: must not import backend.*.

Reads the SAME scenario JSON as fake_acp_agent.py ($FAKE_ACP_SCENARIO), so one set of
contract tests can run against both backends. Only the first entry of `prompts` is used
(headless is a single turn). Keys:
  record: path to write what the fake received (argv, mcp config, prompt, tool results)
  prompts: [[actions]]  {"call": tool, "args": {}} | {"permission": "Write", "args": {}} (a tool
                        outside the allowlist: the call is denied, reported in permission_denials)
                        | {"flood": N} | {"sleep": S}
  auth_error_on_prompt: 1 -> "Not logged in" error result, exit 1
  exit_on_prompt: 1       -> the process dies after init
  budget_exceeded: true   -> result subtype error_max_budget_usd
  init_extra_tools: [...] -> extra tool names in the init event (restriction not in effect)
  use_qa_tools: false     -> do not start the real server
  cli_version: "x.y.z"    -> `--version` output (default 9.9.9)
  auth_status: "<state>"   -> `auth status --json` loggedIn = (state == authenticated)
  model_usage: [...]      -> as in fake_acp_agent
"""
import asyncio
import itertools
import json
import os
import sys
from pathlib import Path


def emit(obj):
    sys.stdout.buffer.write((json.dumps(obj) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def scenario():
    p = os.environ.get("FAKE_ACP_SCENARIO")
    return json.loads(Path(p).read_text(encoding="utf-8")) if p else {}


SCEN = scenario()
REC = {"argv": sys.argv[1:], "prompts": [], "calls": [], "mcp_config": None, "mcp_tools": None,
       "env_has_api_key": bool(os.environ.get("ANTHROPIC_API_KEY")), "cwd": os.getcwd()}
_ids = itertools.count(1)
DENIALS = []


def save():
    if SCEN.get("record"):
        tmp = SCEN["record"] + ".tmp"  # atomic: this process can be killed mid-write
        Path(tmp).write_text(json.dumps(REC), encoding="utf-8")
        os.replace(tmp, SCEN["record"])


def arg_after(flag):
    a = sys.argv
    return a[a.index(flag) + 1] if flag in a else None


def assistant(content, mid):
    emit({"type": "assistant", "message": {"id": mid, "type": "message", "role": "assistant", "model": "fake-main",
                                           "content": content}, "session_id": "fake"})


def tool_use(name, args):
    tid = f"toolu_{next(_ids)}"
    assistant([{"type": "tool_use", "id": tid, "name": name, "input": args}], f"msg_{tid}")
    return tid


def tool_result(tid, text, is_error):
    emit({"type": "user", "message": {"role": "user", "content": [
        {"tool_use_id": tid, "type": "tool_result", "is_error": is_error, "content": [{"type": "text", "text": text}]}]},
        "session_id": "fake"})


def result_event(is_error=False, subtype="success", text="done", status=None, terminal="completed"):
    usage = SCEN.get("model_usage") or [{"model": "fake-helper", "token_count": {"totalTokens": 10}},
                                       {"model": "fake-main", "token_count": {"totalTokens": 110}}]
    emit({"type": "result", "subtype": subtype, "is_error": is_error, "result": text, "api_error_status": status,
          "terminal_reason": terminal, "session_id": "fake", "total_cost_usd": 0.01, "permission_denials": DENIALS,
          "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 5, "cache_creation_input_tokens": 7},
          "modelUsage": {u["model"]: {"inputTokens": u["token_count"]["totalTokens"], "outputTokens": 0,
                                      "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0} for u in usage}})


async def main():
    if "--version" in sys.argv:
        print(f"{SCEN.get('cli_version', '9.9.9')} (Claude Code)")
        return 0
    if sys.argv[1:3] == ["auth", "status"]:
        ok = SCEN.get("auth_status", "authenticated") == "authenticated"
        print(json.dumps({"loggedIn": ok, "authMethod": "claude.ai", "email": "someone@example.com"}))
        return 0
    prompt = sys.stdin.buffer.read().decode("utf-8")
    REC["prompts"].append(prompt)
    cfg_path = arg_after("--mcp-config")
    cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8")) if cfg_path else {}
    REC["mcp_config"] = cfg
    save()

    session = None
    stack = None
    tools = [f"mcp__qa-tools__{n}" for n in ("open_page", "snapshot_a11y", "verify_locator", "perform_action",
             "read_requirement", "submit_plan", "submit_spec", "submit_heal")]
    emit({"type": "system", "subtype": "init", "session_id": "fake", "model": "fake-main",
          "tools": tools + SCEN.get("init_extra_tools", []),
          "mcp_servers": [{"name": "qa-tools", "status": "connected"}], "permissionMode": "dontAsk"})
    if SCEN.get("exit_on_prompt") == 1:
        save()
        os._exit(3)
    if SCEN.get("auth_error_on_prompt") == 1:
        emit({"type": "assistant", "error": "authentication_failed", "message": {
            "id": "synthetic", "model": "<synthetic>", "role": "assistant",
            "content": [{"type": "text", "text": "Not logged in · Please run /login"}]}, "session_id": "fake"})
        result_event(True, "success", "Not logged in · Please run /login", None, "api_error")
        return 1

    entry = (cfg.get("mcpServers") or {}).get("qa-tools")
    if entry and SCEN.get("use_qa_tools", True):
        from contextlib import AsyncExitStack  # lazy: importing mcp costs ~4s

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        stack = AsyncExitStack()
        params = StdioServerParameters(command=entry["command"], args=entry["args"], env={**os.environ, **entry.get("env", {})})
        r, w = await stack.enter_async_context(stdio_client(params))
        session = await stack.enter_async_context(ClientSession(r, w))
        await session.initialize()
        REC["mcp_tools"] = [t.name for t in (await session.list_tools()).tools]

    try:
        for a in (SCEN.get("prompts") or [[]])[0]:
            if "sleep" in a:
                await asyncio.sleep(a["sleep"])
            elif "flood" in a:
                for _ in range(a["flood"]):
                    tid = tool_use("mcp__qa-tools__snapshot_a11y", {})
                    tool_result(tid, "ok", False)
            elif "permission" in a:
                name = a["permission"]
                tid = tool_use(name, a.get("args", {}))
                DENIALS.append({"tool_name": name, "tool_use_id": tid, "tool_input": a.get("args", {})})
                tool_result(tid, f"Permission to use {name} was denied", True)
            elif "call" in a and session is not None:
                tid = tool_use(f"mcp__qa-tools__{a['call']}", a.get("args", {}))
                res = await session.call_tool(a["call"], a.get("args", {}))
                text = res.content[0].text if res.content else ""
                REC["calls"].append({"tool": a["call"], "is_error": res.isError, "text": text})
                tool_result(tid, text, bool(res.isError))
            save()
    finally:
        if stack:
            await stack.aclose()
    if SCEN.get("budget_exceeded"):
        result_event(True, "error_max_budget_usd", "budget", None, "budget")
        return 1
    result_event()
    return 0


sys.exit(asyncio.run(main()))
