"""Phase 2: the real qa-tools server over stdio (contract), and the live-app tools
against a real Chromium when one is installed. No model calls."""
from __future__ import annotations

import http.server
import json
import os
import sys
import threading
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from backend.src.qa_tools.browser import BrowserSession
from backend.src.qa_tools.config import QaToolsConfig
from backend.src.qa_tools.tools import TOOL_NAMES, QaTools, ToolRejected

REPO_ROOT = Path(__file__).resolve().parents[2]

# The permission allowlist the ACP host will use (spec §4.2): exactly these tools.
ALLOWLIST = {f"mcp__qa-tools__{n}" for n in (
    "open_page", "snapshot_a11y", "verify_locator", "perform_action",
    "read_requirement", "submit_plan", "submit_spec", "submit_heal",
)}


def _plan(**card_over):
    card = {
        "title": "t", "description": "d", "test_type": "smoke", "priority": "P2",
        "source_ac": "ac", "source_logical_id": "REQ-abc123",
        "tier_sources": {"tier": 1, "confidence": 0.8},
    }
    card.update(card_over)
    return {"test_cards": [card]}


async def _session(run_dir: Path, step="plan"):
    env = {**os.environ, "QA_TOOLS_STEP": step, "QA_TOOLS_RUN_DIR": str(run_dir), "QA_TOOLS_TENANT_ID": "t1"}
    params = StdioServerParameters(command=sys.executable, args=["-m", "backend.src.qa_tools.server"], env=env, cwd=str(REPO_ROOT))
    return stdio_client(params), params


async def test_server_lists_exactly_the_allowlisted_tools(tmp_path):
    client, _ = await _session(tmp_path)
    async with client as (read, write):
        async with ClientSession(read, write) as s:
            init = await s.initialize()
            assert init.serverInfo.name == "qa-tools"
            tools = (await s.list_tools()).tools
    assert {f"mcp__qa-tools__{t.name}" for t in tools} == ALLOWLIST
    assert tuple(t.name for t in tools) == TOOL_NAMES
    by_name = {t.name: t for t in tools}
    # the agent sees the real schema, not a loose object
    assert "test_cards" in by_name["submit_plan"].inputSchema["required"]
    assert by_name["submit_spec"].inputSchema["required"] == ["test_id", "code"]
    assert by_name["submit_plan"].inputSchema["additionalProperties"] is False


async def test_bad_submission_is_an_error_result_then_good_one_is_accepted(tmp_path):
    client, _ = await _session(tmp_path)
    async with client as (read, write):
        async with ClientSession(read, write) as s:
            await s.initialize()
            bad = await s.call_tool("submit_plan", _plan(priority="P9"))
            assert bad.isError is True
            assert "priority" in bad.content[0].text and "2 retries left" in bad.content[0].text
            assert not (tmp_path / "submission.json").exists()
            good = await s.call_tool("submit_plan", _plan())
            assert good.isError is False and json.loads(good.content[0].text) == {"accepted": True}
    doc = json.loads((tmp_path / "submission.json").read_text(encoding="utf-8"))
    assert doc["value"]["test_cards"][0]["source_logical_id"] == "REQ-abc123"


async def test_server_locks_after_the_retry_budget(tmp_path):
    client, _ = await _session(tmp_path)
    async with client as (read, write):
        async with ClientSession(read, write) as s:
            await s.initialize()
            for _ in range(3):
                assert (await s.call_tool("submit_plan", _plan(priority="P9"))).isError
            locked = await s.call_tool("submit_plan", _plan())
            assert locked.isError and "too many invalid" in locked.content[0].text
    assert not (tmp_path / "submission.json").exists()


async def test_unknown_tool_is_an_error_result(tmp_path):
    client, _ = await _session(tmp_path)
    async with client as (read, write):
        async with ClientSession(read, write) as s:
            await s.initialize()
            res = await s.call_tool("run_shell", {"command": "ls"})
    assert res.isError


def test_server_refuses_to_start_without_run_config(tmp_path):
    import subprocess

    env = {k: v for k, v in os.environ.items() if not k.startswith("QA_TOOLS_")}
    proc = subprocess.run([sys.executable, "-m", "backend.src.qa_tools.server"], cwd=REPO_ROOT, env=env,
                          capture_output=True, text=True, timeout=60, input="")
    assert proc.returncode == 2 and "QA_TOOLS_STEP" in proc.stderr


# --- real Chromium against a local page ----------------------------------------

PAGE = b"""<!doctype html><title>Cart</title>
<label>Code <input id=c></label><button onclick="document.getElementById('m').textContent='Applied '+document.getElementById('c').value">Apply</button>
<button>Place order</button><p id=m data-testid=msg></p>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *a):
        pass


@pytest.fixture
def local_app():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


async def test_live_tools_against_real_chromium(tmp_path, local_app):
    browser = BrowserSession(local_app, "t1", "e1", load_session=lambda t, e: {"cookies": [], "origins": []})
    tools = QaTools(QaToolsConfig(step="generate", run_dir=tmp_path, tenant_id="t1", environment_id="e1", base_url=local_app), browser=browser)
    try:
        try:
            await tools.call("open_page", {"url": local_app + "/"})
        except Exception as e:  # no Chromium in this environment (e.g. CI without `playwright install`)
            if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
                pytest.skip("Chromium is not installed")
            raise
        snap = await tools.call("snapshot_a11y", {})
        assert "Apply" in snap["snapshot"] and "msg" in snap["snapshot"]
        ok = await tools.call("verify_locator", {"description": "apply", "role": "button", "name": "Apply"})
        assert ok["verified"] and ok["strategy"] == "role"
        bad = await tools.call("verify_locator", {"description": "ghost", "role": "button", "name": "Nope"})
        assert bad["verified"] is False
        await tools.call("perform_action", {"action": "fill", "role": "textbox", "name": "Code", "value": "SAVE10"})
        await tools.call("perform_action", {"action": "click", "role": "button", "name": "Apply"})
        assert "Applied SAVE10" in (await tools.call("snapshot_a11y", {}))["snapshot"]
        with pytest.raises(ToolRejected, match="refused"):
            await tools.call("perform_action", {"action": "click", "role": "button", "name": "Place order"})
        with pytest.raises(ToolRejected, match="origin"):
            await tools.call("open_page", {"url": "http://example.com/"})
    finally:
        await tools.close()
