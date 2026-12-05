"""Phase 6: what is specific to `claude -p`: the restriction flags, the init-event guard,
the version gate, limits counted from the stream, and the stream parser itself.
(The behaviour shared with AcpBackend is in test_authoring_agent_contract.py.) No model calls."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from backend.src.authoring.acp.errors import StepFailedError, StepLimitError
from backend.src.authoring.agent_common import Counters
from backend.src.authoring.headless import stream
from backend.src.authoring.headless.backend import HeadlessClaudeBackend
from backend.src.authoring.headless.settings import HeadlessSettings
from backend.tests.test_acp_backend import GOOD_PLAN, _plan_input

FAKE = Path(__file__).parent / "fixtures" / "fake_claude.py"


@pytest.fixture
def make(tmp_path, monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
        monkeypatch.delenv(k, raising=False)

    async def fake_retrieve(session, **kw):
        return {"chunks": [{"display_ref": "REQ v1 §1", "logical_id": "REQ-a1b2c3", "content": "x"}], "bugs": []}

    monkeypatch.setattr("backend.src.knowledge.retrieval.retrieve_for_planning", fake_retrieve)

    def build(scenario: dict | None = None, **kw):
        record = tmp_path / "record.json"
        path = tmp_path / "scenario.json"
        path.write_text(json.dumps({"record": str(record), "use_qa_tools": False, **(scenario or {})}), encoding="utf-8")
        monkeypatch.setenv("FAKE_ACP_SCENARIO", str(path))
        return HeadlessClaudeBackend(HeadlessSettings(run_dir_base=str(tmp_path / "runs"), **kw), argv=[sys.executable, str(FAKE)]), record

    return build


def _rec(p: Path) -> dict:
    return json.loads(p.read_text(encoding="utf-8"))


# --- the command line (flags confirmed in SPIKES.md §4) -----------------------------------

async def test_command_contract_restricts_the_agent_to_qa_tools(make, tmp_path):
    backend, record = make({"prompts": [[{"call": "submit_plan", "args": GOOD_PLAN}]], "use_qa_tools": True}, max_budget_usd=1.5)
    await backend.plan(_plan_input())
    r = _rec(record)
    argv = r["argv"]

    def after(flag):
        return argv[argv.index(flag) + 1]

    assert "-p" in argv and after("--output-format") == "stream-json" and "--verbose" in argv
    assert "--strict-mcp-config" in argv  # account connectors cannot leak in
    assert after("--tools") == ""  # no built-in tools at all
    assert after("--allowedTools") == "mcp__qa-tools__*"
    assert after("--permission-mode") == "dontAsk"  # everything else is denied without asking
    assert after("--max-budget-usd") == "1.5"
    assert "--no-session-persistence" in argv  # never writes sessions into ~/.claude
    for forbidden in ("--resume", "-c", "--continue", "--dangerously-skip-permissions", "--add-dir", "--settings"):
        assert forbidden not in argv
    assert "--model" not in argv  # the CLI's own default unless configured
    # the prompt travels on stdin (Windows command lines are limited), never on argv
    assert "submit_plan" in r["prompts"][0] and not any("submit_plan" in a for a in argv)
    # only qa-tools, and its env is exactly the per-run configuration
    servers = r["mcp_config"]["mcpServers"]
    assert list(servers) == ["qa-tools"]
    assert servers["qa-tools"]["env"]["QA_TOOLS_STEP"] == "plan" and servers["qa-tools"]["env"]["QA_TOOLS_TENANT_ID"] == "t1"
    # runs in the scratch run dir: no CLAUDE.md / project settings of ours
    assert Path(r["cwd"]).parent == (tmp_path / "runs")


async def test_model_flag_is_passed_only_when_configured(make):
    backend, record = make({"prompts": [[]]}, model="claude-sonnet-5-5")
    with pytest.raises(StepFailedError):
        await backend.plan(_plan_input())
    argv = _rec(record)["argv"]
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5"


# --- guards ------------------------------------------------------------------------------------

async def test_a_session_that_is_not_restricted_is_stopped(make):
    """If the flags stop working (new CLI version), the init event shows extra tools: kill the run."""
    backend, _ = make({"init_extra_tools": ["Write", "Bash"], "prompts": [[{"sleep": 30}]]})
    with pytest.raises(StepFailedError, match="not restricted to qa-tools.*Write"):
        await backend.plan(_plan_input())


async def test_budget_cap_is_a_step_limit(make):
    backend, _ = make({"budget_exceeded": True, "prompts": [[]]}, max_budget_usd=0.5)
    with pytest.raises(StepLimitError, match="max-budget-usd cap of 0.5"):
        await backend.plan(_plan_input())


async def test_assistant_turn_limit(make):
    backend, _ = make({"prompts": [[{"flood": 40}, {"sleep": 30}]]}, max_assistant_turns=3)
    with pytest.raises(StepLimitError, match="more than 3 assistant turns"):
        await backend.plan(_plan_input())


async def test_old_cli_version_is_refused_before_any_run(make):
    backend, record = make({"cli_version": "2.0.0", "prompts": [[]]})
    with pytest.raises(StepFailedError, match="2.0.0 is older than the required 2.1.336"):
        await backend.plan(_plan_input())
    assert not record.exists()  # nothing was launched


async def test_missing_cli_is_a_clear_error(make):
    backend, _ = make({})
    backend._argv = ["definitely-not-claude-xyz"]
    with pytest.raises(StepFailedError, match="is Claude Code installed"):
        await backend.plan(_plan_input())


async def test_describe_reads_the_cli_version(make):
    backend, _ = make({"cli_version": "2.1.400"})
    info = await backend.describe()
    assert (info.agent.name, info.agent.version) == ("claude-code", "2.1.400")


# --- stream parsing ------------------------------------------------------------------------------

def test_parse_version():
    assert stream.parse_version("2.1.337 (Claude Code)") == (2, 1, 337)
    assert stream.parse_version("v10.0.1") == (10, 0, 1) and stream.parse_version("nope") is None
    assert stream.parse_version("2.1.337") > stream.parse_version("2.1.336") > stream.parse_version("2.0.999")


# trimmed copies of the events recorded in spikes/acp/logs (Phase 0)
NOAUTH_ASSISTANT = {"type": "assistant", "error": "authentication_failed", "message": {
    "model": "<synthetic>", "id": "x", "content": [{"type": "text", "text": "Not logged in · Please run /login"}]}}
NOAUTH_RESULT = {"type": "result", "is_error": True, "api_error_status": None, "terminal_reason": "api_error",
                 "result": "Not logged in · Please run /login"}
BADKEY_RESULT = {"type": "result", "is_error": True, "api_error_status": 401, "terminal_reason": "api_error",
                 "result": "Invalid API key · Fix external API key"}
OK_RESULT = {"type": "result", "is_error": False, "subtype": "success", "result": "done"}


@pytest.mark.parametrize("event,expected", [
    (NOAUTH_ASSISTANT, True), (NOAUTH_RESULT, True), (BADKEY_RESULT, True), (OK_RESULT, False),
    ({"type": "result", "is_error": True, "result": "overloaded", "api_error_status": 529}, False),
    ({"type": "assistant", "message": {"content": []}}, False),
])
def test_is_auth_failure(event, expected):
    assert stream.is_auth_failure(event) is expected


def test_state_counts_each_tool_use_and_message_once():
    c = Counters()
    st = stream.StreamState(c, max_tool_calls=10, max_assistant_turns=10)
    msg = {"id": "m1", "model": "fake", "content": [{"type": "tool_use", "id": "t1", "name": "mcp__qa-tools__open_page", "input": {}}]}
    for _ in range(3):  # the CLI emits one event per content block, all with the same message id
        st.feed({"type": "assistant", "message": msg})
    assert (c.tool_calls, c.turns, c.denied) == (1, 1, 0)
    st.feed({"type": "assistant", "message": {"id": "m2", "model": "fake", "content": [
        {"type": "tool_use", "id": "t2", "name": "Bash", "input": {}}]}})
    assert (c.tool_calls, c.turns, c.denied) == (2, 2, 1)  # a tool outside the allowlist is an attempt
    st.feed({"type": "result", "permission_denials": [{"tool_name": "Bash"}, {"tool_name": "Write"}]})
    assert c.denied == 2  # the CLI's own count can only raise it, never double count


def test_init_event_guard():
    ok = {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5", "tools": ["mcp__qa-tools__submit_plan"],
          "mcp_servers": [{"name": "qa-tools", "status": "connected"}]}
    st = stream.StreamState(Counters(), 10, 10)
    st.feed(ok)
    assert st.init_problem is None and st.model == "claude-sonnet-5-5"
    for bad, needle in (
        ({**ok, "tools": ok["tools"] + ["Write"]}, "Write"),
        ({**ok, "mcp_servers": ok["mcp_servers"] + [{"name": "claude_ai_Docs", "status": "connected"}]}, "other MCP servers"),
        ({**ok, "mcp_servers": [{"name": "qa-tools", "status": "failed"}]}, "failed to start"),
    ):
        st = stream.StreamState(Counters(), 10, 10)
        st.feed(bad)
        assert st.init_problem and needle in st.init_problem


def test_usage_and_main_model():
    result = {"usage": {"input_tokens": 4, "output_tokens": 344, "cache_read_input_tokens": 18019, "cache_creation_input_tokens": 18109},
              "modelUsage": {"claude-haiku-5-5": {"inputTokens": 10, "outputTokens": 5},
                             "claude-sonnet-5-5": {"inputTokens": 4, "outputTokens": 344, "cacheReadInputTokens": 18019}}}
    assert stream.usage_from_result(result) == {"inputTokens": 4, "outputTokens": 344, "cachedReadTokens": 18019,
                                                "cachedWriteTokens": 18109, "totalTokens": 4 + 344 + 18019 + 18109}
    assert stream.main_model(result, "fallback") == "claude-sonnet-5-5"
    assert stream.main_model({}, "fallback") == "fallback" and stream.usage_from_result({}) is None
