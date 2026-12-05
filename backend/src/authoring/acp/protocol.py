"""ACP wire protocol (v1) over a child process's stdio: the ONLY module that knows
how to talk to an agent. Newline-delimited JSON-RPC 2.0. Everything adapter-specific
(`_meta.claudeCode.options`, pinned adapter version) lives here, so a future adapter
change touches one file. Wire shapes are from spikes/acp/SPIKES.md.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import time
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable

from backend.src.authoring.acp.errors import AcpProcessExited, AcpRpcError

PROTOCOL_VERSION = 1
AUTH_REQUIRED_CODE = -32000

RequestHandler = Callable[[str, dict[str, Any]], Awaitable[Any]]
NotificationHandler = Callable[[str, dict[str, Any]], None]


def resolve_command(command: str, args: list[str]) -> list[str]:
    """`npx` is `npx.cmd` on Windows; asyncio's exec needs the real file."""
    return [shutil.which(command) or command, *args]


class MethodNotFound(Exception):
    """Raised by a request handler for a method the client does not offer."""


class AcpConnection:
    def __init__(
        self,
        argv: list[str],
        *,
        transcript_path: Path,
        on_request: RequestHandler,
        on_notification: NotificationHandler,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> None:
        self._argv, self._env, self._cwd = argv, env, cwd
        self._on_request, self._on_notification = on_request, on_notification
        self._transcript = open(transcript_path, "w", encoding="utf-8")
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._tasks: list[asyncio.Task] = []
        self.stderr_tail: deque[str] = deque(maxlen=40)
        self.closed = False

    # -- transcript -------------------------------------------------------
    def _log(self, direction: str, msg: dict[str, Any]) -> None:
        if self._transcript.closed:
            return
        self._transcript.write(json.dumps({"t": int(time.time() * 1000), "dir": direction, "m": msg}) + "\n")
        self._transcript.flush()

    # -- lifecycle --------------------------------------------------------
    async def start(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            *self._argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=self._env, cwd=self._cwd, limit=32 * 1024 * 1024,
        )
        self._tasks = [asyncio.create_task(self._read_stdout()), asyncio.create_task(self._drain_stderr())]

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                proc.stdin.close()  # type: ignore[union-attr]
            except Exception:
                pass
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._fail_pending(AcpProcessExited("agent connection closed"))
        self._transcript.close()

    def _fail_pending(self, exc: Exception) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    # -- io ---------------------------------------------------------------
    async def _drain_stderr(self) -> None:
        assert self._proc and self._proc.stderr
        while line := await self._proc.stderr.readline():
            self.stderr_tail.append(line.decode("utf-8", "replace").rstrip()[:300])

    async def _read_stdout(self) -> None:
        assert self._proc and self._proc.stdout
        try:
            while line := await self._proc.stdout.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue  # stray non-protocol output
                if not isinstance(msg, dict):
                    continue
                self._log("in", msg)
                if "method" in msg and "id" in msg:
                    self._tasks.append(asyncio.create_task(self._serve(msg)))
                elif "method" in msg:
                    self._on_notification(msg["method"], msg.get("params") or {})
                elif "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        err = msg.get("error")
                        if err:
                            fut.set_exception(AcpRpcError(err.get("code", 0), str(err.get("message", ""))))
                        else:
                            fut.set_result(msg.get("result"))
        finally:
            self._fail_pending(AcpProcessExited("agent exited: " + " | ".join(list(self.stderr_tail)[-3:])))

    async def _send(self, msg: dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        self._log("out", msg)
        self._proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def _serve(self, msg: dict[str, Any]) -> None:
        """Answer an agent -> client request."""
        try:
            result = await self._on_request(msg["method"], msg.get("params") or {})
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        except MethodNotFound:
            reply = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "Method not found"}}
        except Exception as e:  # a handler bug must not hang the agent
            reply = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(e)[:200]}}
        try:
            await self._send(reply)
        except Exception:
            pass

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        if self.closed:
            raise AcpProcessExited("agent connection closed")
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return await fut

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})


# -- ACP calls ---------------------------------------------------------------

async def initialize(conn: AcpConnection) -> dict[str, Any]:
    # fs/terminal are NOT offered. This does not restrict the agent (Phase 0 finding);
    # restriction is the tools:[] + strict-mcp-config + deny-by-default layers below.
    return await conn.request("initialize", {
        "protocolVersion": PROTOCOL_VERSION,
        "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
        "clientInfo": {"name": "tracewright", "version": "0"},
    })


def new_session_params(cwd: str, mcp_servers: list[dict[str, Any]]) -> dict[str, Any]:
    """session/new params. `_meta.claudeCode.options` is adapter-specific:
    tools [] removes the built-in tools; strict-mcp-config stops account-level
    connectors leaking in (SPIKES.md §3, layers 1 and 2)."""
    return {
        "cwd": cwd,
        "mcpServers": mcp_servers,
        "_meta": {"claudeCode": {"options": {"tools": [], "extraArgs": {"strict-mcp-config": None}}}},
    }


def mcp_server_entry(name: str, command: str, args: list[str], env: dict[str, str]) -> dict[str, Any]:
    # env is an array of {name, value} in ACP, not an object
    return {"name": name, "command": command, "args": args,
            "env": [{"name": k, "value": v} for k, v in env.items()]}


async def open_session(conn: AcpConnection, cwd: str, mcp_servers: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    """initialize -> session/new -> session/set_mode default (layer 3)."""
    init = await initialize(conn)
    session = await conn.request("session/new", new_session_params(cwd, mcp_servers))
    session_id = session["sessionId"]
    await conn.request("session/set_mode", {"sessionId": session_id, "modeId": "default"})
    return init, session_id


async def prompt(conn: AcpConnection, session_id: str, text: str) -> dict[str, Any]:
    return await conn.request("session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]}) or {}


def is_auth_error(exc: BaseException) -> bool:
    return isinstance(exc, AcpRpcError) and (
        exc.code == AUTH_REQUIRED_CODE or "authentication required" in exc.message.lower()
    )


def permission_reply(params: dict[str, Any], allow: bool) -> dict[str, Any]:
    """Answer session/request_permission. Allow picks `allow_once` only (never an
    allow_always option); otherwise reject, or cancel when no reject option exists."""
    options = params.get("options") or []
    want = "allow_once" if allow else "reject_once"
    for o in options:
        if o.get("kind") == want:
            return {"outcome": {"outcome": "selected", "optionId": o["optionId"]}}
    return {"outcome": {"outcome": "cancelled"}}


def requested_tool_name(params: dict[str, Any]) -> str:
    call = params.get("toolCall") or {}
    meta_name = ((call.get("_meta") or {}).get("claudeCode") or {}).get("toolName")
    return str(call.get("name") or meta_name or "")


def main_model(prompt_result: dict[str, Any]) -> str | None:
    """The model that did the most work: a prompt can also use a small helper model."""
    usage = (((prompt_result.get("_meta") or {}).get("quota") or {}).get("model_usage")) or []
    best, best_tokens = None, -1
    for u in usage:
        tokens = ((u.get("token_count") or {}).get("totalTokens")) or 0
        if u.get("model") and tokens > best_tokens:
            best, best_tokens = u["model"], tokens
    return best
