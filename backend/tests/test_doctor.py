"""Phase 5: `qa doctor`. Each check has a passing and a failing test. No model calls:
the agent is the scripted fake from fixtures/fake_acp_agent.py (which drives the real
qa-tools server)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from backend.src import cli
from backend.src.authoring.acp.settings import PINNED_ADAPTER, AcpSettings
from backend.src.authoring.settings import AuthoringSettings
from backend.src.doctor import acp_preflight, checks, runner
from backend.src.doctor.acp_preflight import CLAUDE_ADAPTER, parse_mcp_status
from backend.src.doctor.types import CheckResult, DoctorContext

FAKE = Path(__file__).parent / "fixtures" / "fake_acp_agent.py"
ALL_API = {"plan": "api", "generate": "api", "heal": "api"}
PLAN_ACP = {"plan": "acp", "generate": "api", "heal": "api"}
# what the real adapter 0.114.0 answers to "/mcp" (recorded in the Phase 5 spike)
MCP_OK = "**MCP servers:** 1 (1 connected)\n\n**Connected**\n- `qa-tools`: 8 tools"
MCP_FAILED = ("**MCP servers:** 1 (1 failed)\n\n**Failed**\n- `qa-tools`: Connection closed\n\n"
              "Run `/mcp reconnect <server>` to reconnect one server")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def make_ctx(tmp_path, monkeypatch):
    def make(routing=None, scenario=None, deployment="local", agent_name=CLAUDE_ADAPTER, **acp_kw) -> DoctorContext:
        # Default: canned /mcp text and no real qa-tools server (importing mcp costs ~4s per test).
        # Tests that need the real server pass use_qa_tools=True and mcp_text=None.
        base = {"auth_status": "authenticated", "mcp_command": True, "agent_name": agent_name,
                "agent_version": "0.114.0", "use_qa_tools": False, "mcp_text": MCP_OK, **(scenario or {})}
        path = tmp_path / "scenario.json"
        path.write_text(json.dumps(base), encoding="utf-8")
        monkeypatch.setenv("FAKE_ACP_SCENARIO", str(path))
        acp_kw.setdefault("agent_args", [PINNED_ADAPTER])
        return DoctorContext(
            routing=routing or PLAN_ACP, acp=AcpSettings(**acp_kw), authoring=AuthoringSettings(deployment=deployment),
            repo_root=Path(__file__).resolve().parents[2], agent_argv=[sys.executable, str(FAKE)], timeout_s=60,
        )

    return make


def by_id(results, id):
    return next(r for r in results if r.id == id)


# --- node / scaffold / browsers ---------------------------------------------------

@pytest.mark.parametrize("version,status", [("v22.1.0", "pass"), ("v20.0.0", "pass"), ("v18.19.0", "fail"), (None, "fail"), ("weird", "fail")])
def test_node(monkeypatch, make_ctx, version, status):
    monkeypatch.setattr(checks, "_node_version", lambda: version)
    r = checks.check_node(make_ctx())
    assert r.status == status
    assert (r.fix is None) == (status == "pass")


def test_scaffold(tmp_path, make_ctx):
    ctx = make_ctx()
    ctx.repo_root = tmp_path
    r = checks.check_scaffold(ctx)
    assert r.status == "fail" and "pnpm install" in r.fix
    bin_dir = tmp_path / "test-scaffold" / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "playwright").write_text("")
    assert checks.check_scaffold(ctx).status == "fail"  # tsc still missing
    (bin_dir / "tsc.cmd").write_text("")  # Windows shim counts
    assert checks.check_scaffold(ctx).status == "pass"


async def test_browsers(monkeypatch, make_ctx):
    monkeypatch.setattr(checks, "_chromium_path", lambda: "/x/chromium")
    assert (await checks.check_browsers(make_ctx())).status == "pass"
    monkeypatch.setattr(checks, "_chromium_path", lambda: None)
    r = await checks.check_browsers(make_ctx())
    assert r.status == "fail" and "playwright install" in r.fix

    def boom():
        raise RuntimeError("driver missing")

    monkeypatch.setattr(checks, "_chromium_path", boom)
    assert (await checks.check_browsers(make_ctx())).status == "fail"


# --- config / routing --------------------------------------------------------------

def test_config(make_ctx):
    assert checks.check_config(make_ctx()).status == "pass"
    ctx = make_ctx()
    ctx.config_error = "classifier_samples: Input should be >= 1"
    r = checks.check_config(ctx)
    assert r.status == "fail" and "classifier_samples" in r.message


def test_build_context_turns_a_bad_setting_into_a_failed_check(monkeypatch):
    monkeypatch.setenv("CLASSIFIER_SAMPLES", "0")
    ctx = runner.build_context()
    assert ctx.config_error and "classifier_samples" in ctx.config_error
    assert checks.check_config(ctx).status == "fail"
    monkeypatch.setenv("CLASSIFIER_SAMPLES", "3")
    assert runner.build_context().config_error is None


@pytest.mark.parametrize("routing,status", [
    (ALL_API, "pass"), (PLAN_ACP, "pass"),
    ({**ALL_API, "heal": "acp"}, "fail"),            # heal is not served by acp
    ({**ALL_API, "plan": "bogus"}, "fail"),
    ({**ALL_API, "generate": "headless-claude"}, "pass"),  # served since Phase 6
    ({**ALL_API, "heal": "headless-claude"}, "fail"),
])
def test_routing(make_ctx, routing, status):
    [r] = checks.check_routing(make_ctx(routing=routing))
    assert r.status == status


# --- auth mode + key expectations ----------------------------------------------------

def test_auth_mode_not_applicable_without_acp(make_ctx):
    ctx = make_ctx(routing=ALL_API, deployment="server")
    assert checks.check_auth_mode(ctx)[0].status == "pass"


def test_server_mode_fails_local_user_cli(make_ctx):
    """Spec acceptance criterion: `qa doctor` fails server mode + local_user_cli."""
    r = by_id(checks.check_auth_mode(make_ctx(deployment="server")), "auth_mode")
    assert r.status == "fail" and "local_user_cli" in r.message and "BEDROCK" in r.fix
    ok = by_id(checks.check_auth_mode(make_ctx(deployment="local")), "auth_mode")
    assert ok.status == "pass" and "local_user_cli" in ok.message


def test_server_mode_with_api_key_bedrock_or_vertex_passes(make_ctx, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    # the key is withheld from the agent by default, so server mode still fails ...
    assert by_id(checks.check_auth_mode(make_ctx(deployment="server")), "auth_mode").status == "fail"
    # ... until it is explicitly passed
    r = by_id(checks.check_auth_mode(make_ctx(deployment="server", pass_api_key_to_agent=True)), "auth_mode")
    assert r.status == "pass" and "api_key" in r.message
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    for var, mode in (("CLAUDE_CODE_USE_BEDROCK", "bedrock"), ("CLAUDE_CODE_USE_VERTEX", "vertex")):
        monkeypatch.setenv(var, "1")
        r = by_id(checks.check_auth_mode(make_ctx(deployment="server")), "auth_mode")
        assert r.status == "pass" and mode in r.message
        monkeypatch.delenv(var)


def test_api_key_expectation_warnings(make_ctx, monkeypatch):
    # key in env + flag off = the API backend's key is withheld from the agent: fine
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert by_id(checks.check_auth_mode(make_ctx()), "api_key").status == "pass"
    # local dev + key passed on: the agent would bill the key, not the user's plan
    r = by_id(checks.check_auth_mode(make_ctx(pass_api_key_to_agent=True)), "api_key")
    assert r.status == "warn" and "bills the API key" in r.message
    # the other way round: expects a key but none is set
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    r = by_id(checks.check_auth_mode(make_ctx(pass_api_key_to_agent=True)), "api_key")
    assert r.status == "warn" and "not set" in r.message
    assert by_id(checks.check_auth_mode(make_ctx()), "api_key").status == "pass"


# --- qa-tools server ---------------------------------------------------------------------

async def test_qa_tools_server_lists_its_tools(make_ctx):
    r = await checks.check_qa_tools_server(make_ctx())
    assert r.status == "pass" and "submit_plan" in r.message


async def test_qa_tools_server_that_cannot_start_fails(make_ctx):
    ctx = make_ctx(qa_tools_python="definitely-not-a-python-xyz")
    ctx.timeout_s = 20
    r = await checks.check_qa_tools_server(ctx)
    assert r.status == "fail" and r.fix


async def test_qa_tools_not_checked_without_acp(make_ctx):
    assert (await checks.check_qa_tools_server(make_ctx(routing=ALL_API))).status == "pass"


# --- ACP agent preflight -------------------------------------------------------------------

async def test_acp_preflight_passes_against_a_healthy_agent(make_ctx):
    # this one drives the REAL qa-tools server: the fake reports the tool count it actually saw
    results = await acp_preflight.check_acp_agent(make_ctx(scenario={"use_qa_tools": True, "mcp_text": None}))
    assert [r.status for r in results] == ["pass", "pass", "pass"], results
    assert by_id(results, "acp_tools").message.startswith("qa-tools connected with 8 tools")
    assert "someone@example.com" not in json.dumps([r.to_dict() for r in results])  # no account details


async def test_acp_preflight_skipped_without_acp_routing(make_ctx):
    [r] = await acp_preflight.check_acp_agent(make_ctx(routing=ALL_API))
    assert r.status == "pass" and "not checked" in r.message


async def test_acp_agent_that_dies_during_initialize_fails(make_ctx):
    [r] = await acp_preflight.check_acp_agent(make_ctx(scenario={"exit_on_init": True}))
    assert r.id == "acp_agent" and r.status == "fail"


async def test_acp_agent_command_that_does_not_exist_fails(make_ctx):
    ctx = make_ctx()
    ctx.agent_argv = ["definitely-not-a-command-xyz"]
    [r] = await acp_preflight.check_acp_agent(ctx)
    assert r.status == "fail" and "AUTHORING_ACP_AGENT_COMMAND" in r.fix


async def test_acp_adapter_version_mismatch_warns(make_ctx):
    results = await acp_preflight.check_acp_agent(make_ctx(scenario={"agent_version": "0.200.0"}))
    r = by_id(results, "acp_agent")
    assert r.status == "warn" and "0.114.0" in r.message and "0.200.0" in r.message


async def test_login_expired_fails_in_local_mode_only(make_ctx, monkeypatch):
    local = await acp_preflight.check_acp_agent(make_ctx(scenario={"auth_status": "unauthenticated"}))
    r = by_id(local, "acp_auth")
    assert r.status == "fail" and '"claude"' in r.fix
    # with an API key the agent's local login is not the credential in use
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    keyed = await acp_preflight.check_acp_agent(
        make_ctx(scenario={"auth_status": "unauthenticated"}, pass_api_key_to_agent=True))
    assert by_id(keyed, "acp_auth").status == "pass"


async def test_agent_that_cannot_report_login_warns(make_ctx):
    # an adapter that does not advertise auth/status: no cost-free way to know
    ctx = make_ctx(scenario={"auth_status": None})
    results = await acp_preflight.check_acp_agent(ctx)
    assert by_id(results, "acp_auth").status == "warn"


@pytest.mark.parametrize("scenario,needle", [
    ({"mcp_text": MCP_FAILED}, "Connection closed"),
    ({"mcp_text": MCP_OK + "\n- `claude_ai_Claude_Docs`: 12 tools"}, "claude_ai_Claude_Docs"),
    ({"mcp_text": "**MCP servers:** 1 (1 connected)\n\n**Connected**\n- `qa-tools`: 31 tools"}, "31 tools"),
])
async def test_tool_set_problems_fail(make_ctx, scenario, needle):
    r = by_id(await acp_preflight.check_acp_agent(make_ctx(scenario=scenario)), "acp_tools")
    assert r.status == "fail" and needle in r.message


async def test_mcp_command_that_spends_tokens_is_not_trusted(make_ctx):
    r = by_id(await acp_preflight.check_acp_agent(make_ctx(scenario={"mcp_tokens": 500})), "acp_tools")
    assert r.status == "warn" and "500 tokens" in r.message


async def test_non_claude_agents_never_get_the_mcp_prompt(make_ctx, tmp_path):
    record = tmp_path / "rec.json"
    ctx = make_ctx(agent_name="some-other-agent", agent_args=[], scenario={"record": str(record)})
    results = await acp_preflight.check_acp_agent(ctx)
    assert by_id(results, "acp_tools").status == "warn"
    # "/mcp" would be a model prompt for an unknown agent: it must not have been sent
    assert json.loads(record.read_text(encoding="utf-8"))["prompts"] == []


def test_parse_mcp_status_on_recorded_adapter_output():
    assert parse_mcp_status(MCP_OK) == ({"qa-tools": 8}, {})
    assert parse_mcp_status(MCP_FAILED) == ({}, {"qa-tools": "Connection closed"})
    assert parse_mcp_status("**MCP servers:** 0") == ({}, {})


# --- runner + CLI ---------------------------------------------------------------------------

@pytest.fixture
def stub_host_checks(monkeypatch):
    monkeypatch.setattr(checks, "_node_version", lambda: "v22.0.0")
    monkeypatch.setattr(checks, "_chromium_path", lambda: "/x/chromium")
    # CI does not install test-scaffold's node_modules; the check itself is tested with tmp dirs above
    monkeypatch.setattr(checks, "check_scaffold", lambda ctx: CheckResult("scaffold", "test-scaffold dependencies", "pass", "stubbed"))
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)  # do not leak .env into the test process


async def test_runner_reports_ok_for_a_healthy_setup(make_ctx, stub_host_checks):
    report = await runner.run_doctor(make_ctx())
    assert report.ok, [c for c in report.checks if c.status == "fail"]
    assert {c.id for c in report.checks} >= {"config", "routing", "node", "scaffold", "browsers", "auth_mode",
                                              "api_key", "qa_tools", "acp_agent", "acp_auth", "acp_tools"}


def test_cli_json_output_and_exit_codes(make_ctx, stub_host_checks, monkeypatch, capsys):
    monkeypatch.setattr(runner, "build_context", lambda: make_ctx(routing=ALL_API))
    assert cli.main(["doctor", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True and data["deployment"] == "local"
    assert all({"id", "title", "status", "message", "fix"} <= set(c) for c in data["checks"])


def test_cli_exits_1_for_server_mode_with_a_local_login(make_ctx, stub_host_checks, monkeypatch, capsys):
    monkeypatch.setattr(runner, "build_context", lambda: make_ctx(deployment="server"))
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "[FAIL] Agent auth mode" in out and "fix:" in out and out.strip().endswith("1 failed, 0 warnings, 13 checks")
    monkeypatch.setattr(runner, "build_context", lambda: make_ctx(deployment="server"))
    assert cli.main(["doctor", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_cli_warnings_do_not_fail_the_run(make_ctx, stub_host_checks, monkeypatch, capsys):
    ctx = make_ctx(scenario={"agent_version": "0.200.0"})  # pin mismatch = warn
    monkeypatch.setattr(runner, "build_context", lambda: ctx)
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[WARN] ACP agent" in out and "OK: 0 failed, 1 warnings" in out


# --- headless-claude backend -------------------------------------------------------------------

HEADLESS_ROUTED = {"plan": "headless-claude", "generate": "headless-claude", "heal": "api"}


@pytest.fixture
def make_hctx(tmp_path, monkeypatch):
    from backend.src.authoring.headless.settings import HeadlessSettings

    def make(scenario=None, routing=None, deployment="local", argv=None, **kw) -> DoctorContext:
        path = tmp_path / "hscenario.json"
        path.write_text(json.dumps({"use_qa_tools": False, **(scenario or {})}), encoding="utf-8")
        monkeypatch.setenv("FAKE_ACP_SCENARIO", str(path))
        return DoctorContext(
            routing=routing or HEADLESS_ROUTED, acp=AcpSettings(), authoring=AuthoringSettings(deployment=deployment),
            headless=HeadlessSettings(**kw), repo_root=Path(__file__).resolve().parents[2],
            headless_argv=argv or [sys.executable, str(Path(__file__).parent / "fixtures" / "fake_claude.py")], timeout_s=60,
        )

    return make


async def test_headless_preflight_passes_for_a_logged_in_current_cli(make_hctx):
    from backend.src.doctor import headless_preflight

    results = await headless_preflight.check_headless(make_hctx())
    assert [(r.id, r.status) for r in results] == [("headless_cli", "pass"), ("headless_auth", "pass")]
    assert "someone@example.com" not in json.dumps([r.to_dict() for r in results])  # never echo the account


async def test_headless_preflight_skipped_when_not_routed(make_hctx):
    from backend.src.doctor import headless_preflight

    [r] = await headless_preflight.check_headless(make_hctx(routing=ALL_API))
    assert r.status == "pass" and "not checked" in r.message


async def test_headless_cli_missing_or_too_old_fails(make_hctx):
    from backend.src.doctor import headless_preflight

    [missing] = await headless_preflight.check_headless(make_hctx(argv=["definitely-not-claude-xyz"]))
    assert missing.status == "fail" and "on PATH" in missing.fix
    [old] = await headless_preflight.check_headless(make_hctx(scenario={"cli_version": "2.0.0"}))
    assert old.status == "fail" and "2.1.336" in old.message and old.fix == "claude update"


async def test_headless_login_fails_in_local_mode_only(make_hctx, monkeypatch):
    from backend.src.doctor import headless_preflight

    out = await headless_preflight.check_headless(make_hctx(scenario={"auth_status": "unauthenticated"}))
    assert by_id(out, "headless_auth").status == "fail" and '"claude"' in by_id(out, "headless_auth").fix
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    keyed = await headless_preflight.check_headless(
        make_hctx(scenario={"auth_status": "unauthenticated"}, pass_api_key_to_agent=True))
    assert by_id(keyed, "headless_auth").status == "pass"  # the local login is not the credential in use


def test_server_mode_fails_a_headless_backend_on_a_local_login(make_hctx, monkeypatch):
    r = by_id(checks.check_auth_mode(make_hctx(deployment="server")), "auth_mode")
    assert r.status == "fail" and "headless-claude" in r.message
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    ok = by_id(checks.check_auth_mode(make_hctx(deployment="server", pass_api_key_to_agent=True)), "auth_mode")
    assert ok.status == "pass" and "headless-claude: api_key" in ok.message


def test_key_warnings_name_the_backend(make_hctx, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    r = by_id(checks.check_auth_mode(make_hctx(pass_api_key_to_agent=True)), "api_key")
    assert r.status == "warn" and "headless-claude" in r.message


async def test_qa_tools_server_is_checked_for_headless_too(make_hctx):
    assert (await checks.check_qa_tools_server(make_hctx())).status == "pass"


async def test_runner_includes_the_headless_checks(make_hctx, stub_host_checks):
    report = await runner.run_doctor(make_hctx())
    assert report.ok, [c for c in report.checks if c.status == "fail"]
    assert {"headless_cli", "headless_auth", "qa_tools"} <= {c.id for c in report.checks}


# -- qa mcp registrations (Phase 7) ----------------------------------------------------

def _dev_ctx(project_dir):
    return DoctorContext(routing=ALL_API, acp=AcpSettings(), authoring=AuthoringSettings(), project_dir=project_dir)


def test_dev_mcp_not_registered_is_a_pass(tmp_path):
    r = checks.check_dev_mcp(_dev_ctx(tmp_path))
    assert r.status == "pass" and "not registered" in r.message


def test_dev_mcp_registered_is_a_pass(tmp_path):
    cli.main(["init", "--tenant-id", "t", "--dir", str(tmp_path), "--yes", "--client", "claude"])
    r = checks.check_dev_mcp(_dev_ctx(tmp_path))
    assert r.status == "pass" and "claude" in r.message


def test_dev_mcp_stale_python_path_warns(tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps(
        {"mcpServers": {"tracewright": {"command": str(tmp_path / "gone" / "python.exe"), "args": []}}}), encoding="utf-8")
    r = checks.check_dev_mcp(_dev_ctx(tmp_path))
    assert r.status == "warn" and "claude" in r.message and "qa init" in r.fix
