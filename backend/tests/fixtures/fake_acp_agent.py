"""A scripted fake ACP agent (no model). Speaks ACP v1 over stdio with the wire shapes
recorded in spikes/acp/SPIKES.md, and, when scripted, drives the REAL qa-tools MCP
server it is handed in session/new. Standalone: must not import backend.*.

Scenario JSON (path in $FAKE_ACP_SCENARIO):
  record: path to write what the agent received (session/new params, prompts, tool results)
  prompts: one list of actions per session/prompt call:
    {"call": "<tool>", "args": {...}}   ask permission, then call the qa-tools tool
    {"permission": "Write", "args": {}}  ask permission for a built-in tool (writes ESCAPED.txt if allowed)
    {"fs_read": true}                    send an fs/read_text_file request to the client
    {"flood": N}                         emit N tool_call updates
    {"sleep": S}
  auth_error_on_prompt: N   -> the Nth prompt fails with -32000 "Authentication required"
  exit_on_prompt: N         -> the process dies during the Nth prompt
  model_usage: [...]        -> returned in the prompt result _meta.quota
  qa doctor support:
  agent_name / agent_version -> agentInfo (the Claude adapter name enables the /mcp check)
  auth_status: "<state>"    -> advertise auth/status and answer it with this state
  mcp_command: true         -> answer a "/mcp" prompt locally (0 tokens) from the real server's tool list
  mcp_text: "<markdown>"    -> answer "/mcp" with this text instead
  mcp_tokens: N             -> usage.totalTokens reported for "/mcp" (default 0)
  exit_on_init: true        -> die during initialize
"""
import asyncio
import itertools
import json
import os
import sys
import threading
from pathlib import Path

SCEN = json.loads(Path(os.environ["FAKE_ACP_SCENARIO"]).read_text(encoding="utf-8"))
REC: dict = {"initialize": None, "session/new": None, "session/set_mode": None, "prompts": [], "calls": [],
             "permission_outcomes": [], "fs_read": None}
_ids = itertools.count(1000)
_tool_ids = itertools.count(1)
pending: dict = {}


def send(msg):
    sys.stdout.buffer.write((json.dumps(msg) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def save():
    if SCEN.get("record"):
        tmp = SCEN["record"] + ".tmp"  # atomic: the agent can be killed mid-write
        Path(tmp).write_text(json.dumps(REC), encoding="utf-8")
        os.replace(tmp, SCEN["record"])


async def ask(method, params):
    fut = asyncio.get_running_loop().create_future()
    rid = next(_ids)
    pending[rid] = fut
    send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
    return await fut


def update(sid, **fields):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": fields}})


async def mcp_runner(entry, requests):
    from mcp import ClientSession, StdioServerParameters  # lazy: ~4s import, skipped when unused
    from mcp.client.stdio import stdio_client

    env = {**os.environ, **{e["name"]: e["value"] for e in entry.get("env", [])}}
    params = StdioServerParameters(command=entry["command"], args=entry["args"], env=env)
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            REC["mcp_tools"] = [t.name for t in (await s.list_tools()).tools]
            while True:
                item = await requests.get()
                if item is None:
                    return
                tool, args, fut = item
                res = await s.call_tool(tool, args)
                fut.set_result((res.isError, res.content[0].text if res.content else ""))


async def run_prompt(n, rid, sid, text, mcp_requests):
    REC["prompts"].append(text)
    save()
    if SCEN.get("exit_on_prompt") == n:
        os._exit(3)
    if SCEN.get("auth_error_on_prompt") == n:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "Authentication required"}})
        return
    actions = (SCEN.get("prompts") or [])[n - 1] if n - 1 < len(SCEN.get("prompts") or []) else []
    for a in actions:
        if "sleep" in a:
            await asyncio.sleep(a["sleep"])
        elif "flood" in a:
            for _ in range(a["flood"]):
                update(sid, sessionUpdate="tool_call", toolCallId=f"flood-{next(_tool_ids)}", name="mcp__qa-tools__snapshot_a11y",
                       status="pending", title="x", kind="other", rawInput={})
                await asyncio.sleep(0.01)
        elif "fs_read" in a:
            resp = await ask("fs/read_text_file", {"sessionId": sid, "path": "/etc/passwd"})
            REC["fs_read"] = resp
        elif "permission" in a or "call" in a:
            name = a.get("permission") or f"mcp__qa-tools__{a['call']}"
            tid = f"toolu_{next(_tool_ids)}"
            update(sid, sessionUpdate="tool_call", toolCallId=tid, name=name, status="pending", title=name, kind="other",
                   rawInput=a.get("args", {}), _meta={"claudeCode": {"toolName": name}})
            resp = await ask("session/request_permission", {
                "sessionId": sid,
                "toolCall": {"toolCallId": tid, "name": name, "status": "pending", "title": name, "kind": "other",
                             "rawInput": a.get("args", {}), "content": [], "_meta": {"claudeCode": {"toolName": name}}},
                "options": [{"optionId": "allow-once", "name": "Yes", "kind": "allow_once"},
                            {"optionId": "allow-with-updates", "name": "Yes, always", "kind": "allow_always"},
                            {"optionId": "reject", "name": "No", "kind": "reject_once"}],
            })
            chosen = ((resp.get("result") or {}).get("outcome") or {})
            REC["permission_outcomes"].append({"tool": name, "outcome": chosen})
            allowed = chosen.get("outcome") == "selected" and chosen.get("optionId") == "allow-once"
            if not allowed:
                continue
            if "permission" in a:  # a built-in tool that should never have been allowed
                Path(SCEN.get("escape_path") or "ESCAPED.txt").write_text("escaped", encoding="utf-8")
                continue
            fut = asyncio.get_running_loop().create_future()
            await mcp_requests.put((a["call"], a.get("args", {}), fut))
            is_error, out = await fut
            REC["calls"].append({"tool": a["call"], "is_error": is_error, "text": out})
        save()
    send({"jsonrpc": "2.0", "id": rid, "result": {
        "stopReason": "end_turn", "usage": {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120},
        "_meta": {"quota": {"model_usage": SCEN.get("model_usage") or [
            {"model": "fake-helper", "token_count": {"totalTokens": 10}},
            {"model": "fake-main", "token_count": {"totalTokens": 110}}]}}}})


async def run_mcp_command(rid, sid):
    text = SCEN.get("mcp_text")
    if text is None:
        for _ in range(400):  # the real qa-tools server is started by session/new
            if REC.get("mcp_tools") is not None:
                break
            await asyncio.sleep(0.05)
        n = len(REC.get("mcp_tools") or [])
        text = f"**MCP servers:** 1 (1 connected)\n\n**Connected**\n- `qa-tools`: {n} tools"
    update(sid, sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})
    send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn",
          "usage": {"totalTokens": SCEN.get("mcp_tokens", 0)}}})


async def main():
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()

    def reader():
        for line in sys.stdin.buffer:
            try:
                loop.call_soon_threadsafe(q.put_nowait, json.loads(line))
            except ValueError:
                pass
        loop.call_soon_threadsafe(q.put_nowait, None)

    threading.Thread(target=reader, daemon=True).start()
    mcp_requests: asyncio.Queue = asyncio.Queue()
    mcp_task = None
    prompt_no = 0
    tasks = []
    while True:
        msg = await q.get()
        if msg is None:
            break
        if "method" not in msg:  # a response to something we asked
            fut = pending.pop(msg.get("id"), None)
            if fut and not fut.done():
                fut.set_result(msg)
            continue
        m, p, rid = msg["method"], msg.get("params") or {}, msg.get("id")
        if m == "initialize":
            if SCEN.get("exit_on_init"):
                os._exit(3)
            REC["initialize"] = p
            REC["env_has_api_key"] = bool(os.environ.get("ANTHROPIC_API_KEY"))
            caps = {"auth": {"status": {}}} if SCEN.get("auth_status") else {}
            send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": caps,
                  "agentInfo": {"name": SCEN.get("agent_name", "fake-acp-agent"), "title": "Fake",
                                "version": SCEN.get("agent_version", "9.9.9")}, "authMethods": []}})
        elif m == "session/new":
            REC["session/new"] = p
            entry = next((s for s in p.get("mcpServers", []) if s["name"] == "qa-tools"), None)
            if entry and SCEN.get("use_qa_tools", True):
                mcp_task = asyncio.create_task(mcp_runner(entry, mcp_requests))
            send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "fake-session", "modes": {}, "configOptions": []}})
        elif m == "session/set_mode":
            REC["session/set_mode"] = p
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif m == "auth/status":
            send({"jsonrpc": "2.0", "id": rid, "result": {"state": SCEN.get("auth_status", "authenticated"),
                  "accounts": [{"email": "someone@example.com"}]}})
        elif m == "session/prompt" and SCEN.get("mcp_command") and (p.get("prompt") or [{}])[0].get("text", "").strip() == "/mcp":
            tasks.append(asyncio.create_task(run_mcp_command(rid, p["sessionId"])))
        elif m == "session/prompt":
            prompt_no += 1
            text = (p.get("prompt") or [{}])[0].get("text", "")
            tasks.append(asyncio.create_task(run_prompt(prompt_no, rid, p["sessionId"], text, mcp_requests)))
        elif m == "session/cancel":
            pass
        save()
    await mcp_requests.put(None)
    if mcp_task:
        await asyncio.wait_for(mcp_task, 10)


asyncio.run(main())
