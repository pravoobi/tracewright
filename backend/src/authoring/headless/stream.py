"""Parsing of `claude -p --output-format stream-json --verbose` events (shapes recorded in
spikes/acp/logs/headless-*.jsonl). Pure functions and one small state holder: no I/O."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from backend.src.authoring.agent_common import ALLOWED_TOOLS, Counters

_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def parse_version(text: str) -> tuple[int, int, int] | None:
    m = _VERSION.search(text or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def is_auth_failure(event: dict[str, Any]) -> bool:
    """A `result` (or the synthetic assistant message before it) that means "not logged in"
    or "bad credentials" (SPIKES.md §5: exit 1, is_error, api_error_status 401 / 'Not logged in')."""
    if event.get("type") == "assistant" and str(event.get("error") or "").startswith("authentication"):
        return True
    if event.get("type") != "result" or not event.get("is_error"):
        return False
    text = str(event.get("result") or "").lower()
    return (
        event.get("api_error_status") in (401, 403)
        or "not logged in" in text
        or "invalid api key" in text
        or "/login" in text
    )


@dataclass
class StreamState:
    counters: Counters
    max_tool_calls: int
    max_assistant_turns: int
    model: str | None = None
    session_id: str | None = None
    init_problem: str | None = None  # the session is not restricted to qa-tools
    result: dict[str, Any] | None = None
    auth_failed: bool = False
    _messages: set[str] = field(default_factory=set)
    _denied_ids: set[str] = field(default_factory=set)

    def feed(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self.model = event.get("model") or self.model
            self.session_id = event.get("session_id")
            self.init_problem = self._check_init(event)
        elif kind == "assistant":
            if is_auth_failure(event):
                self.auth_failed = True
            msg = event.get("message") or {}
            mid = str(msg.get("id") or "")
            if mid and mid not in self._messages and msg.get("model") != "<synthetic>":
                self._messages.add(mid)
                self.counters.turns += 1
                if self.counters.turns > self.max_assistant_turns and not self.counters.limit:
                    self.counters.limit = f"more than {self.max_assistant_turns} assistant turns"
            for block in msg.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    self._tool_use(block)
        elif kind == "result":
            self.result = event
            if is_auth_failure(event):
                self.auth_failed = True
            # Claude's own refusals (permission_denials) are attempts we blocked, too.
            self.counters.denied = max(self.counters.denied, len(event.get("permission_denials") or []))

    def _tool_use(self, block: dict[str, Any]) -> None:
        tid = str(block.get("id"))
        if tid in self.counters.seen:
            return
        self.counters.seen.add(tid)
        self.counters.tool_calls += 1
        if str(block.get("name")) not in ALLOWED_TOOLS and tid not in self._denied_ids:
            self._denied_ids.add(tid)
            self.counters.denied += 1
        if self.counters.tool_calls > self.max_tool_calls and not self.counters.limit:
            self.counters.limit = f"more than {self.max_tool_calls} tool calls"

    @staticmethod
    def _check_init(event: dict[str, Any]) -> str | None:
        """The restriction flags must have taken effect: only qa-tools, nothing else."""
        extra = [t for t in event.get("tools") or [] if t not in ALLOWED_TOOLS]
        servers = [s.get("name") for s in event.get("mcp_servers") or [] if isinstance(s, dict)]
        problems = []
        if extra:
            problems.append(f"unexpected tools available: {', '.join(map(str, extra[:5]))}")
        if [s for s in servers if s != "qa-tools"]:
            problems.append("other MCP servers are loaded")
        failed = [s.get("name") for s in event.get("mcp_servers") or [] if isinstance(s, dict) and s.get("status") == "failed"]
        if failed:
            problems.append(f"MCP server failed to start: {', '.join(map(str, failed))}")
        return "; ".join(problems) or None


def usage_from_result(result: dict[str, Any]) -> dict[str, Any] | None:
    u = result.get("usage")
    if not isinstance(u, dict):
        return None
    inp, out = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
    read, write = int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0)
    usage = {"inputTokens": inp, "outputTokens": out, "cachedReadTokens": read, "cachedWriteTokens": write,
             "totalTokens": inp + out + read + write}
    cost = result.get("total_cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        usage["costUsd"] = float(cost)  # the CLI's own (notional on a subscription) figure
    return usage


def main_model(result: dict[str, Any], fallback: str | None) -> str | None:
    """The model that did the most work (a run can also use a small helper model)."""
    usage = result.get("modelUsage") or {}
    best, best_tokens = None, -1
    for name, u in usage.items():
        if not isinstance(u, dict):
            continue
        tokens = sum(int(u.get(k) or 0) for k in ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"))
        if tokens > best_tokens:
            best, best_tokens = name, tokens
    return best or fallback
