"""`qa init`: register the `qa mcp` server in the config files of the developer's MCP clients.

Rules: merge, never overwrite (other servers and keys stay as they are); idempotent; refuse to
touch a file that does not parse; verify the result before anything is written; write
atomically. Comments in .codex/config.toml are preserved because only the tracewright table
is replaced, as text."""
from __future__ import annotations

import difflib
import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from backend.src.authoring.agent_common import REPO_ROOT

SERVER_KEY = "tracewright"
CLIENT_FILES = {"claude": ".mcp.json", "cursor": ".cursor/mcp.json", "codex": ".codex/config.toml"}


class RegisterError(Exception):
    pass


def server_entry(
    tenant_id: str, environment_id: str | None = None, base_url: str | None = None, python: str | None = None,
) -> dict[str, Any]:
    """Client entries have no cwd and the server must start in the repo root (package import,
    .env), so the command changes directory itself, as the qa-tools entry does."""
    root = str(REPO_ROOT)
    code = (f"import os, sys; os.chdir({root!r}); sys.path.insert(0, {root!r}); "
            "from backend.src.cli import main; sys.exit(main(['mcp']))")
    env = {"QA_MCP_TENANT_ID": tenant_id}
    if environment_id:
        env["QA_MCP_ENVIRONMENT_ID"] = environment_id
    if base_url:
        env["QA_MCP_BASE_URL"] = base_url
    return {"command": python or sys.executable, "args": ["-c", code], "env": env}


@dataclass
class Change:
    client: str
    path: Path
    status: Literal["created", "updated", "unchanged"]
    before: str
    after: str

    def diff(self) -> str:
        return "".join(difflib.unified_diff(
            self.before.splitlines(keepends=True), self.after.splitlines(keepends=True),
            fromfile=str(self.path), tofile=str(self.path)))


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _plan_json(client: str, path: Path, entry: dict[str, Any]) -> Change:
    before = _read(path)
    try:
        data = json.loads(before) if before.strip() else {}
    except ValueError as e:
        raise RegisterError(f"{path} is not valid JSON ({e}); fix it or remove it, nothing was written") from None
    if not isinstance(data, dict):
        raise RegisterError(f"{path} does not hold a JSON object; nothing was written")
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise RegisterError(f"{path}: 'mcpServers' is not an object; nothing was written")
    new_entry = {"type": "stdio", **entry} if client == "claude" else dict(entry)
    if servers.get(SERVER_KEY) == new_entry:
        return Change(client, path, "unchanged", before, before)
    servers[SERVER_KEY] = new_entry
    after = json.dumps(data, indent=2) + "\n"
    return Change(client, path, "updated" if before.strip() else "created", before, after)


_HEADER = re.compile(r"^\s*\[\[?\s*([^\[\]]+?)\s*\]\]?\s*(#.*)?$")


def _strip_table(text: str) -> str:
    """Remove [mcp_servers.tracewright] and its sub-tables, leaving every other line as is."""
    out: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        m = _HEADER.match(line)
        if m:
            name = m.group(1).replace('"', "").replace("'", "").replace(" ", "")
            skipping = name == f"mcp_servers.{SERVER_KEY}" or name.startswith(f"mcp_servers.{SERVER_KEY}.")
        if not skipping:
            out.append(line)
    return "".join(out)


def _plan_toml(client: str, path: Path, entry: dict[str, Any]) -> Change:
    import tomli_w

    before = _read(path)
    try:
        existing = tomllib.loads(before)
    except tomllib.TOMLDecodeError as e:
        raise RegisterError(f"{path} is not valid TOML ({e}); fix it or remove it, nothing was written") from None
    if (existing.get("mcp_servers") or {}).get(SERVER_KEY) == entry:
        return Change(client, path, "unchanged", before, before)
    stripped = _strip_table(before).rstrip()
    block = tomli_w.dumps({"mcp_servers": {SERVER_KEY: entry}})
    after = (stripped + "\n\n" if stripped else "") + block
    expected = json.loads(json.dumps(existing))  # deep copy
    expected.setdefault("mcp_servers", {})[SERVER_KEY] = entry
    try:
        ok = tomllib.loads(after) == expected
    except tomllib.TOMLDecodeError:
        ok = False
    if not ok:  # e.g. mcp_servers written as an inline table: do not guess
        raise RegisterError(f"could not edit {path} safely (unusual mcp_servers layout); add the entry by hand")
    return Change(client, path, "updated" if before.strip() else "created", before, after)


def plan(client: str, project_dir: Path, entry: dict[str, Any]) -> Change:
    path = project_dir / CLIENT_FILES[client]
    return (_plan_toml if client == "codex" else _plan_json)(client, path, entry)


def apply(change: Change) -> None:
    change.path.parent.mkdir(parents=True, exist_ok=True)
    tmp = change.path.with_name(change.path.name + ".tmp")
    tmp.write_text(change.after, encoding="utf-8", newline="")
    os.replace(tmp, change.path)


def registered_command(client: str, project_dir: Path) -> str | None:
    """The command of an existing tracewright entry, for doctor; None if absent or unreadable."""
    path = project_dir / CLIENT_FILES[client]
    try:
        text = path.read_text(encoding="utf-8")
        data = tomllib.loads(text) if client == "codex" else json.loads(text)
        servers = data.get("mcp_servers" if client == "codex" else "mcpServers") or {}
        command = (servers.get(SERVER_KEY) or {}).get("command")
        return command if isinstance(command, str) else None
    except (OSError, ValueError):
        return None
