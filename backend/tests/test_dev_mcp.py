"""qa mcp (spec §4.7): tool behaviour, run_tests summarising, isolation from qa-tools, and
the real stdio server started from the entry `qa init` writes. No model, no browser."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from backend.src.dev_mcp import register, runs
from backend.src.dev_mcp.config import ConfigError, DevMcpConfig
from backend.src.dev_mcp.server import TOOL_SPECS
from backend.src.dev_mcp.tools import TOOL_NAMES, DevTools
from backend.src.qa_tools.tools import TOOL_NAMES as QA_TOOL_NAMES
from backend.src.qa_tools.tools import ToolRejected
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

FAKE_PW = Path(__file__).parent / "fixtures" / "fake_playwright.py"


def spec(title: str, status: str, error: str | None = None, duration: int = 100) -> dict:
    res = {"status": status, "duration": duration}
    if error:
        res["errors"] = [{"message": error}]
    return {"title": title, "file": "x.spec.ts", "tests": [{"results": [res]}]}


def report(*specs_by_suite: tuple[str, list[dict]]) -> dict:
    return {"suites": [{"title": t, "specs": s, "suites": []} for t, s in specs_by_suite]}


class FakeData:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def list_requirements(self, tenant_id, chunk_type, limit):
        self.calls.append(("reqs", tenant_id, chunk_type, limit))
        return [{"logical_id": "REQ-a1", "summary": "x"}]

    async def list_cards(self, tenant_id, approval_status, limit):
        self.calls.append(("cards", tenant_id, approval_status, limit))
        return [{"test_id": "TC-1"}]

    async def environment_url(self, tenant_id, name):
        self.calls.append(("env", tenant_id, name))
        return {"staging": "http://staging.test", "nourl": None}.get(name, False)


@pytest.fixture
def scaffold(tmp_path):
    d = tmp_path / "scaffold"
    d.mkdir()
    return d


@pytest.fixture
def make(scaffold, tmp_path, monkeypatch):
    data = FakeData()

    def build(rep: dict | None = None, **cfg) -> DevTools:
        record = tmp_path / "rec.json"
        monkeypatch.setenv("FAKE_PW_RECORD", str(record))
        if rep is not None:
            path = tmp_path / "report.json"
            path.write_text(json.dumps(rep), encoding="utf-8")
            monkeypatch.setenv("FAKE_PW_REPORT", str(path))
        config = DevMcpConfig(tenant_id="tenant-1", scaffold_dir=scaffold,
                              playwright_cmd=(sys.executable, str(FAKE_PW)), **cfg)
        return DevTools(config, data=data)

    build.data = data
    build.record = lambda: json.loads((tmp_path / "rec.json").read_text(encoding="utf-8"))
    return build


# -- surface ---------------------------------------------------------------------

def test_tool_surface_is_the_specified_eight_and_disjoint_from_qa_tools():
    assert TOOL_NAMES == ("list_requirements", "get_requirement", "get_test_plan", "run_tests",
                          "explore_page", "verify_locator", "resize_viewport", "propose_heal")
    assert tuple(TOOL_SPECS) == TOOL_NAMES
    # the authoring sandbox must not gain developer tools, nor the developer server submit_*
    assert not set(TOOL_NAMES) & set(QA_TOOL_NAMES) - {"verify_locator"}
    assert not any(n.startswith("submit_") for n in TOOL_NAMES)


def test_config_requires_tenant():
    with pytest.raises(ConfigError):
        DevMcpConfig.from_env({})
    assert DevMcpConfig.from_env({"QA_MCP_TENANT_ID": "t"}).tenant_id == "t"


# -- reads -------------------------------------------------------------------------

async def test_reads_use_the_configured_tenant_only(make):
    tools = make()
    assert (await tools.call("list_requirements", {"chunk_type": "business_rule", "limit": 5}))["count"] == 1
    await tools.call("get_test_plan", {"approval_status": "approved"})
    assert make.data.calls == [("reqs", "tenant-1", "business_rule", 5), ("cards", "tenant-1", "approved", 50)]
    with pytest.raises(ToolRejected):  # there is no tenant argument to smuggle in
        await tools.call("list_requirements", {"tenant_id": "other"})


@pytest.mark.parametrize("limit", [0, 101, "5", True])
async def test_limit_is_bounded(make, limit):
    with pytest.raises(ToolRejected):
        await make().call("list_requirements", {"limit": limit})


async def test_get_requirement_reuses_qa_tools_validation(make):
    with pytest.raises(ToolRejected, match="REQ-"):
        await make().call("get_requirement", {"logical_id": "etc/passwd"})


async def test_propose_heal_is_listed_but_proposes_nothing(make):
    out = await make().call("propose_heal", {"test_id": "TC-1"})
    assert out["status"] == "not_implemented"


async def test_unknown_tool_and_bad_args(make):
    with pytest.raises(ToolRejected):
        await make().call("write_file", {})
    with pytest.raises(ToolRejected):
        await make().call("resize_viewport", {"width": 10, "height": 10})
    with pytest.raises(ToolRejected, match="not configured"):
        await make().call("resize_viewport", {"width": 800, "height": 600})  # no environment: no browser


async def test_live_page_tools_refuse_foreign_origin(make):
    tools = make(base_url="http://app.test")
    with pytest.raises(ToolRejected, match="origin"):
        await tools.call("explore_page", {"url": "http://evil.test/"})


# -- run_tests -----------------------------------------------------------------------

REPORT = report(
    ("TC-DISCOUNT-001: Discount", [spec("applies", "passed"), spec("rejects", "failed", "\x1b[31mExpected 20\x1b[0m")]),
    ("TC-DISCOUNT-0010: Other", [spec("x", "passed")]),
    ("TC-2: Skipped", [spec("s", "skipped")]),
)


async def test_run_tests_summarises_and_strips_ansi(make):
    out = await make(REPORT).call("run_tests", {})
    assert (out["total"], out["passed"], out["failed"], out["skipped"]) == (4, 2, 1, 1)
    assert out["failures"] == [{"test_id": "TC-DISCOUNT-001", "title": "rejects", "file": "x.spec.ts", "error": "Expected 20"}]
    assert "\x1b" not in json.dumps(out)


async def test_run_tests_one_card_is_exact(make):
    tools = make(REPORT)
    out = await tools.call("run_tests", {"test_id": "TC-DISCOUNT-001"})
    assert out["total"] == 2  # TC-DISCOUNT-0010 is a different card
    argv = make.record()["argv"]
    assert argv[:2] == ["test", "--reporter=json"] and argv[2] == "--grep" and argv[3].startswith("TC-DISCOUNT-001")
    assert make.record()["cwd"].endswith("scaffold")


@pytest.mark.parametrize("bad", ["x; rm -rf /", "TC-1 --update-snapshots", "--grep=a", "tc-1", "TC-" + "A" * 200, 5])
async def test_run_tests_rejects_anything_but_a_card_id(make, bad):
    with pytest.raises(ToolRejected):
        await make(REPORT).call("run_tests", {"test_id": bad})
    assert make.data.calls == []  # rejected before any database access


async def test_run_tests_environment_sets_base_url(make):
    await make(REPORT).call("run_tests", {"environment": "staging"})
    assert make.record()["env"]["BASE_URL"] == "http://staging.test"
    with pytest.raises(ToolRejected, match="no environment named"):
        await make(REPORT).call("run_tests", {"environment": "prod"})
    with pytest.raises(ToolRejected, match="no URL"):
        await make(REPORT).call("run_tests", {"environment": "nourl"})


async def test_run_tests_child_env_has_no_secrets(make, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("DB_PASSWORD", "pw")
    monkeypatch.setenv("HARMLESS", "1")
    await make(REPORT).call("run_tests", {})
    env = make.record()["env"]
    assert "ANTHROPIC_API_KEY" not in env and "DB_PASSWORD" not in env and env["HARMLESS"] == "1"


async def test_run_tests_failure_list_is_capped(make):
    many = report(("TC-9: Many", [spec(f"t{i}", "failed", "boom") for i in range(30)]))
    out = await make(many).call("run_tests", {})
    assert out["failed"] == 30 and len(out["failures"]) == runs.MAX_FAILURES and out["failures_truncated"]


async def test_run_tests_no_json_is_a_clear_error(make):
    with pytest.raises(ToolRejected, match="no JSON report.*no tests found"):
        await make(None).call("run_tests", {})


async def test_run_tests_timeout(make, monkeypatch):
    monkeypatch.setenv("FAKE_PW_SLEEP", "30")
    with pytest.raises(ToolRejected, match="timed out"):
        await make(REPORT, run_timeout_s=1).call("run_tests", {})


async def test_run_tests_missing_scaffold(make, scaffold):
    scaffold.rmdir()
    with pytest.raises(ToolRejected, match="scaffold was not found"):
        await make(REPORT).call("run_tests", {})


# -- the real stdio server, started from the entry `qa init` writes ---------------------

async def test_server_started_from_init_entry_lists_tools_and_runs():
    entry = register.server_entry("tenant-1")
    params = StdioServerParameters(command=entry["command"], args=entry["args"], env={**__import__("os").environ, **entry["env"]})
    import os

    with open(os.devnull, "w") as errlog:
        async with stdio_client(params, errlog=errlog) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            assert tuple(t.name for t in (await s.list_tools()).tools) == TOOL_NAMES
            heal = await s.call_tool("propose_heal", {})
            assert not heal.isError and "not_implemented" in heal.content[0].text
            bad = await s.call_tool("run_tests", {"test_id": "nope; rm"})
            assert bad.isError and "TC-XXX" in bad.content[0].text
            wrong = await s.call_tool("list_requirements", {"limit": 9999})  # schema-rejected by the SDK
            assert wrong.isError
