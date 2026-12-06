"""One contract suite, two agent-driven backends (spec Phase 6: "same fake-agent contract
tests as Phase 3"). Each scenario runs against AcpBackend (fake ACP agent) and
HeadlessClaudeBackend (fake `claude -p`); both fakes drive the REAL qa-tools server, so a
submission.json only ever exists if the real schema checks passed. No model calls."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
from backend.src.authoring.acp.backend import AcpBackend
from backend.src.authoring.acp.errors import AuthExpiredError, StepFailedError, StepLimitError
from backend.src.authoring.acp.settings import AcpSettings
from backend.src.authoring.headless.backend import HeadlessClaudeBackend
from backend.src.authoring.headless.settings import HeadlessSettings
from backend.src.authoring.types import AuthoringBackend, GenerateInput, HealInput
from backend.tests.test_acp_backend import (
    BAD_PLAN,
    CARD,
    GOOD_PLAN,
    GOOD_SPEC,
    _plan_input,
    _registry,
)

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(params=["acp", "headless-claude"])
def make_backend(request, tmp_path, monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
        monkeypatch.delenv(k, raising=False)

    async def fake_retrieve(session, **kw):
        return {"chunks": [{"display_ref": "REQ v1 §1", "logical_id": "REQ-a1b2c3", "content": "A valid code reduces the total."}], "bugs": []}

    monkeypatch.setattr("backend.src.knowledge.retrieval.retrieve_for_planning", fake_retrieve)

    def make(scenario: dict, **settings_kw):
        record = tmp_path / "record.json"
        path = tmp_path / "scenario.json"
        path.write_text(json.dumps({"record": str(record), **scenario}), encoding="utf-8")
        monkeypatch.setenv("FAKE_ACP_SCENARIO", str(path))
        runs = str(tmp_path / "runs")
        if request.param == "acp":
            backend = AcpBackend(AcpSettings(run_dir_base=runs, **settings_kw), argv=[sys.executable, str(FIXTURES / "fake_acp_agent.py")])
        else:
            settings_kw.pop("max_prompt_turns", None)  # headless is a single turn
            backend = HeadlessClaudeBackend(HeadlessSettings(run_dir_base=runs, **settings_kw), argv=[sys.executable, str(FIXTURES / "fake_claude.py")])
        return backend, record

    make.backend_id = request.param
    return make


def _rec(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _submit(tool, args):
    return {"call": tool, "args": args}


def test_both_satisfy_the_backend_protocol():
    assert isinstance(AcpBackend(), AuthoringBackend)
    assert isinstance(HeadlessClaudeBackend(), AuthoringBackend)


# --- happy path + provenance ---------------------------------------------------------

async def test_plan_happy_path_and_provenance(make_backend, tmp_path):
    backend, record = make_backend({"prompts": [[_submit("submit_plan", GOOD_PLAN)]]})
    result = await backend.plan(_plan_input())
    card = result.value["test_cards"][0]
    assert card["source_logical_id"] == "REQ-a1b2c3" and card["introduced_in_version"] == "2.4"
    assert card["test_id"].startswith("TC-") and result.value["coverage_gaps"] == ["gap"]
    p = result.provenance
    assert (p.backend, p.auth_mode, p.cache_hit) == (make_backend.backend_id, "local_user_cli", False)
    assert p.agent is not None and p.agent.version != "unknown"
    assert p.model_id == "fake-main"  # the model that did the most work, not the helper
    assert p.tool_call_count == 1 and p.denied_tool_requests == 0
    assert len(p.prompt_template_hash) == 64 and p.approved_by is None
    assert hashlib.sha256(Path(p.transcript_path).read_bytes()).hexdigest() == p.transcript_hash
    assert result.usage and result.usage["totalTokens"] > 0
    assert [x.name for x in (tmp_path / "runs").iterdir()] == ["transcripts"]  # scratch dir is gone
    assert "submit_plan" in _rec(record)["prompts"][0]


async def test_describe_reports_backend_agent_and_template_hashes(make_backend):
    backend, _ = make_backend({})
    info = await backend.describe()
    assert info.backend == make_backend.backend_id and info.auth_mode == "local_user_cli"
    assert set(info.prompt_template_hashes) == {"plan", "generate"}
    assert all(len(h) == 64 for h in info.prompt_template_hashes.values())


# --- invalid submissions --------------------------------------------------------------

async def test_invalid_then_valid_submission_succeeds(make_backend):
    backend, record = make_backend({"prompts": [[_submit("submit_plan", BAD_PLAN), _submit("submit_plan", GOOD_PLAN)]]})
    result = await backend.plan(_plan_input())
    assert result.provenance.tool_call_count == 2
    calls = _rec(record)["calls"]
    assert calls[0]["is_error"] and "priority" in calls[0]["text"] and not calls[1]["is_error"]


async def test_retry_budget_exhausted_fails_the_step(make_backend):
    bad = _submit("submit_plan", BAD_PLAN)
    backend, record = make_backend({"prompts": [[bad, bad, bad, _submit("submit_plan", GOOD_PLAN)]]}, max_prompt_turns=1)
    with pytest.raises(StepFailedError) as e:
        await backend.plan(_plan_input())
    assert "submit_plan" in str(e.value)
    assert "too many invalid" in _rec(record)["calls"][3]["text"]  # the valid one was refused after the lock
    assert Path(e.value.run_dir, "transcript.jsonl").exists()  # kept for diagnosis
    assert not Path(e.value.run_dir, "submission.json").exists()


# --- never pass without a submit_* ----------------------------------------------------

async def test_no_submission_fails_the_step(make_backend):
    backend, _ = make_backend({"prompts": [[]], "use_qa_tools": False}, max_prompt_turns=1)
    with pytest.raises(StepFailedError, match="submit_plan"):
        await backend.plan(_plan_input())


async def test_agent_exit_before_submission_fails(make_backend):
    backend, _ = make_backend({"exit_on_prompt": 1, "use_qa_tools": False})
    with pytest.raises(StepFailedError, match="agent process ended"):
        await backend.plan(_plan_input())


# --- forbidden tools ----------------------------------------------------------------

async def test_forbidden_tools_are_counted_and_do_nothing(make_backend, tmp_path):
    backend, _ = make_backend({"escape_path": str(tmp_path / "ESCAPED.txt"), "prompts": [[
        {"permission": "Write", "args": {"file_path": "x.txt"}},
        {"permission": "Bash", "args": {"command": "ls"}},
        _submit("submit_plan", GOOD_PLAN),
    ]]})
    result = await backend.plan(_plan_input())
    assert result.provenance.denied_tool_requests == 2
    assert not (tmp_path / "ESCAPED.txt").exists()


# --- limits -----------------------------------------------------------------------------

async def test_wall_clock_timeout_and_teardown(make_backend):
    backend, _ = make_backend({"prompts": [[{"sleep": 60}]], "use_qa_tools": False}, plan_timeout_s=3)
    with pytest.raises(StepLimitError, match="timed out"):
        await backend.plan(_plan_input())
    assert not backend._active  # the agent process was torn down


async def test_tool_call_limit(make_backend):
    backend, _ = make_backend({"prompts": [[{"flood": 40}, {"sleep": 30}]], "use_qa_tools": False}, max_tool_calls=5)
    with pytest.raises(StepLimitError, match="more than 5 tool calls"):
        await backend.plan(_plan_input())


# --- auth -------------------------------------------------------------------------------

async def test_auth_failure(make_backend):
    backend, _ = make_backend({"auth_error_on_prompt": 1, "use_qa_tools": False})
    with pytest.raises(AuthExpiredError, match='run "claude" to log in again') as e:
        await backend.plan(_plan_input())
    assert Path(e.value.run_dir, "transcript.jsonl").exists()


async def test_auth_failure_hint_depends_on_auth_mode(make_backend, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    backend, _ = make_backend({"auth_error_on_prompt": 1, "use_qa_tools": False}, pass_api_key_to_agent=True)
    with pytest.raises(AuthExpiredError, match="credentials.*api_key") as e:
        await backend.plan(_plan_input())
    assert "claude" not in str(e.value).split("(")[0]


async def test_api_key_is_not_passed_to_the_agent_by_default(make_backend, monkeypatch):
    """litellm loads .env into os.environ; the agent must not inherit the key and silently bill it."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    backend, record = make_backend({"prompts": [[_submit("submit_plan", GOOD_PLAN)]]})
    result = await backend.plan(_plan_input())
    assert _rec(record)["env_has_api_key"] is False
    assert result.provenance.auth_mode == "local_user_cli"
    assert (await backend.describe()).auth_mode == "local_user_cli"


async def test_api_key_is_passed_when_explicitly_enabled(make_backend, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    backend, record = make_backend({"prompts": [[_submit("submit_plan", GOOD_PLAN)]]}, pass_api_key_to_agent=True)
    result = await backend.plan(_plan_input())
    assert _rec(record)["env_has_api_key"] is True and result.provenance.auth_mode == "api_key"


# --- generate -----------------------------------------------------------------------------

async def test_generate_happy_path_adds_header(make_backend):
    backend, _ = make_backend({"prompts": [[_submit("submit_spec", {"test_id": "TC-001", "code": GOOD_SPEC})]]})
    result = await backend.generate(GenerateInput(
        tenant_id="t1", test_card=CARD, registry=_registry(), environment_id="e1", base_url="http://app.test"))
    assert result.value.strip().endswith(GOOD_SPEC.strip()) and "TC-001" in result.value.split("import")[0]
    assert result.provenance.backend == make_backend.backend_id


async def test_generate_unsafe_code_is_rejected_by_the_server_then_fixed(make_backend):
    unsafe = GOOD_SPEC.replace("expect(1).toBe(1);", "require('child_process');")
    backend, record = make_backend({"prompts": [[
        _submit("submit_spec", {"test_id": "TC-001", "code": unsafe}),
        _submit("submit_spec", {"test_id": "TC-001", "code": GOOD_SPEC}),
    ]]})
    result = await backend.generate(GenerateInput(tenant_id="t1", test_card=CARD, registry=_registry()))
    assert "child_process" not in result.value
    assert _rec(record)["calls"][0]["is_error"]


async def test_heal_is_not_implemented(make_backend):
    backend, _ = make_backend({})
    with pytest.raises(NotImplementedError):
        await backend.heal(HealInput(session=None, test_result_id="x"))
