"""Phase 3: AcpBackend against a scripted fake ACP agent. No model calls.

The fake agent speaks ACP and drives the REAL qa-tools server it is given, so a
submission.json is only ever produced by the real tools."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from backend.src.agents.generator.app_model import AppModelRegistry, PageObject
from backend.src.authoring.acp import protocol
from backend.src.authoring.acp.backend import ALLOWED_TOOLS, AcpBackend, detect_auth_mode
from backend.src.authoring.acp.errors import AuthExpiredError, StepFailedError, StepLimitError
from backend.src.authoring.acp.settings import AcpSettings
from backend.src.authoring.types import GenerateInput, HealInput, PlanInput

FAKE = Path(__file__).parent / "fixtures" / "fake_acp_agent.py"

GOOD_CARD = {
    "title": "Apply a valid code", "description": "Apply SAVE10", "test_type": "functional", "priority": "P1",
    "source_ac": "A valid code reduces the total", "source_logical_id": "REQ-a1b2c3",
    "tier_sources": {"tier": 1, "confidence": 0.9},
}
GOOD_PLAN = {"test_cards": [GOOD_CARD], "coverage_gaps": ["gap"], "clarification_flags": []}
BAD_PLAN = {"test_cards": [{**GOOD_CARD, "priority": "P9"}]}
CARD = {"test_id": "TC-001", "title": "Apply a valid code", "description": "d", "preconditions": None,
        "setup_manifest": [], "test_type": "functional", "priority": "P1",
        "traceability": [{"type": "chunk", "logical_id": "REQ-a1b2c3"}]}
GOOD_SPEC = (
    "import { test, expect } from '../fixtures/authenticated-cart.fixture';\n"
    "import { CartPage } from '../page-objects/CartPage';\n"
    "test('x', async ({ page }) => { const cartPage = new CartPage(page); expect(1).toBe(1); });\n"
)


def _registry():
    reg = AppModelRegistry()
    reg.pages["CartPage"] = PageObject(name="CartPage", url_pattern="/cart", locators={"total": "page.getByTestId('t')"})
    return reg


@pytest.fixture
def make_backend(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_USE_VERTEX", raising=False)

    async def fake_retrieve(session, **kw):
        return {"chunks": [{"display_ref": "REQ v1 §1", "logical_id": "REQ-a1b2c3", "content": "A valid code reduces the total."}], "bugs": []}

    monkeypatch.setattr("backend.src.knowledge.retrieval.retrieve_for_planning", fake_retrieve)

    def make(scenario: dict, **settings_kw):
        record = tmp_path / "record.json"
        scenario = {"record": str(record), "escape_path": str(tmp_path / "ESCAPED.txt"), **scenario}
        path = tmp_path / "scenario.json"
        path.write_text(json.dumps(scenario), encoding="utf-8")
        monkeypatch.setenv("FAKE_ACP_SCENARIO", str(path))
        s = AcpSettings(run_dir_base=str(tmp_path / "runs"), **settings_kw)
        return AcpBackend(s, argv=[sys.executable, str(FAKE)]), record

    return make


def _plan_input():
    return PlanInput(session=None, tenant_id="t1", feature_area="checkout", doc_version="2.4")


def _rec(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# --- happy path + provenance --------------------------------------------------

async def test_plan_happy_path_and_provenance(make_backend, tmp_path):
    backend, record = make_backend({"prompts": [[{"call": "submit_plan", "args": GOOD_PLAN}]]})
    result = await backend.plan(_plan_input())
    card = result.value["test_cards"][0]
    assert card["source_logical_id"] == "REQ-a1b2c3" and card["introduced_in_version"] == "2.4"
    assert card["test_id"].startswith("TC-")  # stamped by the API path's own normaliser
    assert result.value["coverage_gaps"] == ["gap"] and result.value["clarification_flags"] == []
    p = result.provenance
    assert (p.backend, p.auth_mode, p.cache_hit) == ("acp", "local_user_cli", False)
    assert (p.agent.name, p.agent.version) == ("fake-acp-agent", "9.9.9")
    assert p.model_id == "fake-main"  # the model that did the most work, not the helper
    assert p.tool_call_count == 1 and p.denied_tool_requests == 0
    assert len(p.prompt_template_hash) == 64 and p.approved_by is None
    transcript = Path(p.transcript_path)
    assert hashlib.sha256(transcript.read_bytes()).hexdigest() == p.transcript_hash
    assert result.usage == {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120}
    # scratch run dir is gone; only the transcript is kept
    assert [x.name for x in (tmp_path / "runs").iterdir()] == ["transcripts"]
    assert "submit_plan" in _rec(record)["prompts"][0]


async def test_session_params_contract(make_backend):
    """Layers 1-3 of the tool restriction (spec §4.2) and the qa-tools wiring."""
    backend, record = make_backend({"prompts": [[{"call": "submit_plan", "args": GOOD_PLAN}]]})
    await backend.plan(_plan_input())
    r = _rec(record)
    options = r["session/new"]["_meta"]["claudeCode"]["options"]
    assert options["tools"] == []  # layer 1: no built-in tools
    assert options["extraArgs"] == {"strict-mcp-config": None}  # layer 2: no account connectors
    assert r["session/set_mode"]["modeId"] == "default"  # layer 3: every call asks permission
    assert r["initialize"]["protocolVersion"] == 1
    assert r["initialize"]["clientCapabilities"] == {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
    servers = r["session/new"]["mcpServers"]
    assert [s["name"] for s in servers] == ["qa-tools"]  # the agent's ONLY tool source
    env = {e["name"]: e["value"] for e in servers[0]["env"]}  # array of name/value, not an object
    assert env["QA_TOOLS_STEP"] == "plan" and env["QA_TOOLS_TENANT_ID"] == "t1"
    assert {f"mcp__qa-tools__{t}" for t in r["mcp_tools"]} == ALLOWED_TOOLS


# --- invalid submissions, retries ---------------------------------------------

async def test_invalid_then_valid_submission_succeeds(make_backend):
    backend, record = make_backend({"prompts": [[{"call": "submit_plan", "args": BAD_PLAN}, {"call": "submit_plan", "args": GOOD_PLAN}]]})
    result = await backend.plan(_plan_input())
    assert result.provenance.tool_call_count == 2
    calls = _rec(record)["calls"]
    assert calls[0]["is_error"] and "priority" in calls[0]["text"] and not calls[1]["is_error"]


async def test_retry_budget_exhausted_fails_the_step(make_backend, tmp_path):
    bad = {"call": "submit_plan", "args": BAD_PLAN}
    backend, record = make_backend({"prompts": [[bad, bad, bad, {"call": "submit_plan", "args": GOOD_PLAN}]]}, max_prompt_turns=1)
    with pytest.raises(StepFailedError) as e:
        await backend.plan(_plan_input())
    assert "submit_plan" in str(e.value)
    assert "too many invalid" in _rec(record)["calls"][3]["text"]  # the valid one was refused after the lock
    assert Path(e.value.run_dir, "transcript.jsonl").exists()  # kept for diagnosis
    assert not Path(e.value.run_dir, "submission.json").exists()


# --- never pass without a submit_* ----------------------------------------------

async def test_no_submission_gets_follow_ups_then_fails(make_backend):
    backend, record = make_backend({"prompts": [[], [], []], "use_qa_tools": False})
    with pytest.raises(StepFailedError, match="3 prompt turn"):
        await backend.plan(_plan_input())
    prompts = _rec(record)["prompts"]
    assert len(prompts) == 3 and "submit_plan" in prompts[1] and "Do not reply with text" in prompts[1]


async def test_submission_on_a_follow_up_turn_is_accepted(make_backend):
    backend, record = make_backend({"prompts": [[], [{"call": "submit_plan", "args": GOOD_PLAN}]]})
    result = await backend.plan(_plan_input())
    assert len(_rec(record)["prompts"]) == 2 and result.value["test_cards"]


async def test_agent_exit_before_submission_fails(make_backend):
    backend, _ = make_backend({"exit_on_prompt": 1, "use_qa_tools": False})
    with pytest.raises(StepFailedError, match="agent process ended"):
        await backend.plan(_plan_input())


# --- permission denial -------------------------------------------------------------

async def test_forbidden_tools_are_denied_counted_and_do_nothing(make_backend, tmp_path):
    backend, record = make_backend({"prompts": [[
        {"permission": "Write", "args": {"file_path": "x.txt"}},
        {"permission": "Bash", "args": {"command": "ls"}},
        {"permission": "mcp__claude_ai_Claude_Docs__create", "args": {}},
        {"fs_read": True},
        {"call": "submit_plan", "args": GOOD_PLAN},
    ]]})
    result = await backend.plan(_plan_input())
    assert result.provenance.denied_tool_requests == 4  # 3 permission requests + 1 fs/* request
    r = _rec(record)
    outcomes = {o["tool"]: o["outcome"] for o in r["permission_outcomes"]}
    for forbidden in ("Write", "Bash", "mcp__claude_ai_Claude_Docs__create"):
        assert outcomes[forbidden]["optionId"] == "reject"
    assert outcomes["mcp__qa-tools__submit_plan"]["optionId"] == "allow-once"  # never an allow_always option
    assert not (tmp_path / "ESCAPED.txt").exists()
    assert r["fs_read"]["error"]["code"] == -32601


# --- limits -----------------------------------------------------------------------

async def test_wall_clock_timeout(make_backend):
    backend, _ = make_backend({"prompts": [[{"sleep": 60}]], "use_qa_tools": False}, plan_timeout_s=3)
    with pytest.raises(StepLimitError, match="timed out"):
        await backend.plan(_plan_input())
    assert not backend._active  # the agent process was torn down


async def test_tool_call_limit(make_backend):
    backend, _ = make_backend({"prompts": [[{"flood": 40}, {"sleep": 30}]], "use_qa_tools": False}, max_tool_calls=5)
    with pytest.raises(StepLimitError, match="more than 5 tool calls"):
        await backend.plan(_plan_input())


# --- auth -------------------------------------------------------------------------

async def test_auth_failure_at_first_prompt(make_backend):
    backend, _ = make_backend({"auth_error_on_prompt": 1, "use_qa_tools": False})
    with pytest.raises(AuthExpiredError, match='run "claude" to log in again'):
        await backend.plan(_plan_input())


async def test_auth_failure_mid_flow_keeps_the_run_for_diagnosis(make_backend):
    backend, record = make_backend({"prompts": [[], []], "auth_error_on_prompt": 2, "use_qa_tools": False})
    with pytest.raises(AuthExpiredError) as e:
        await backend.plan(_plan_input())
    assert len(_rec(record)["prompts"]) == 2
    assert Path(e.value.run_dir, "transcript.jsonl").exists()


async def test_api_key_is_not_passed_to_the_agent_by_default(make_backend, monkeypatch):
    """litellm loads .env into os.environ; the agent must not inherit the key and silently bill it."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    backend, record = make_backend({"prompts": [[{"call": "submit_plan", "args": GOOD_PLAN}]]})
    result = await backend.plan(_plan_input())
    assert _rec(record)["env_has_api_key"] is False
    assert result.provenance.auth_mode == "local_user_cli"  # provenance matches what the agent really got
    assert (await backend.describe()).auth_mode == "local_user_cli"


async def test_api_key_is_passed_when_explicitly_enabled(make_backend, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    backend, record = make_backend({"prompts": [[{"call": "submit_plan", "args": GOOD_PLAN}]]}, pass_api_key_to_agent=True)
    result = await backend.plan(_plan_input())
    assert _rec(record)["env_has_api_key"] is True and result.provenance.auth_mode == "api_key"


async def test_auth_failure_hint_depends_on_auth_mode(make_backend, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    backend, _ = make_backend({"auth_error_on_prompt": 1, "use_qa_tools": False}, pass_api_key_to_agent=True)
    with pytest.raises(AuthExpiredError, match="credentials.*api_key") as e:
        await backend.plan(_plan_input())
    assert "claude" not in str(e.value).split("(")[0]  # no "log in with claude" advice in server/api mode


# --- generate ---------------------------------------------------------------------

async def test_generate_happy_path_adds_header_and_passes_environment(make_backend):
    backend, record = make_backend({"prompts": [[{"call": "submit_spec", "args": {"test_id": "TC-001", "code": GOOD_SPEC}}]]})
    result = await backend.generate(GenerateInput(
        tenant_id="t1", test_card=CARD, registry=_registry(), environment_id="e1", base_url="http://app.test"))
    assert result.value.strip().endswith(GOOD_SPEC.strip()) and "TC-001" in result.value.split("import")[0]
    assert result.provenance.backend == "acp"
    env = {e["name"]: e["value"] for e in _rec(record)["session/new"]["mcpServers"][0]["env"]}
    assert (env["QA_TOOLS_STEP"], env["QA_TOOLS_ENVIRONMENT_ID"], env["QA_TOOLS_BASE_URL"]) == ("generate", "e1", "http://app.test")
    assert "QA_TOOLS_REGISTRY_PATH" in env


async def test_generate_unsafe_code_is_rejected_by_the_server_then_fixed(make_backend):
    unsafe = GOOD_SPEC.replace("expect(1).toBe(1);", "require('child_process');")
    backend, record = make_backend({"prompts": [[
        {"call": "submit_spec", "args": {"test_id": "TC-001", "code": unsafe}},
        {"call": "submit_spec", "args": {"test_id": "TC-001", "code": GOOD_SPEC}},
    ]]})
    result = await backend.generate(GenerateInput(tenant_id="t1", test_card=CARD, registry=_registry()))
    assert "child_process" not in result.value
    assert _rec(record)["calls"][0]["is_error"]


# --- misc -----------------------------------------------------------------------------

async def test_heal_is_not_implemented_and_describe_reports_the_pin():
    b = AcpBackend(AcpSettings())
    with pytest.raises(NotImplementedError):
        await b.heal(HealInput(session=None, test_result_id="x"))
    info = await b.describe()
    assert info.backend == "acp" and info.agent.name == "@agentclientprotocol/claude-agent-acp" and info.agent.version == "0.114.0"


@pytest.mark.parametrize("env,mode", [
    ({}, "local_user_cli"), ({"ANTHROPIC_API_KEY": "k"}, "api_key"),
    ({"CLAUDE_CODE_USE_BEDROCK": "1", "ANTHROPIC_API_KEY": "k"}, "bedrock"),
    ({"CLAUDE_CODE_USE_VERTEX": "true"}, "vertex"),
])
def test_detect_auth_mode(env, mode):
    assert detect_auth_mode(env) == mode


def test_protocol_helpers():
    opts = [{"optionId": "allow-once", "kind": "allow_once"}, {"optionId": "allow-always", "kind": "allow_always"},
            {"optionId": "reject", "kind": "reject_once"}]
    assert protocol.permission_reply({"options": opts}, True)["outcome"]["optionId"] == "allow-once"
    assert protocol.permission_reply({"options": opts}, False)["outcome"]["optionId"] == "reject"
    assert protocol.permission_reply({"options": [opts[1]]}, True) == {"outcome": {"outcome": "cancelled"}}  # never allow_always
    assert protocol.requested_tool_name({"toolCall": {"_meta": {"claudeCode": {"toolName": "Bash"}}}}) == "Bash"
    assert protocol.main_model({}) is None
    assert protocol.is_auth_error(protocol.AcpRpcError(-32000, "x")) and protocol.is_auth_error(protocol.AcpRpcError(1, "Authentication required"))
    assert not protocol.is_auth_error(protocol.AcpRpcError(-32603, "boom"))
