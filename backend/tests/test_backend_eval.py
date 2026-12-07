"""Phase 8: the authoring-backend eval's logic and the small source hooks it needs. No model."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from backend.evals import backend_eval_lib as lib
from backend.evals import run_backend_eval as harness
from backend.src.authoring.agent_common import AgentStepBackend, Outcome
from backend.src.authoring.api_backend import ApiBackend
from backend.src.authoring.types import GenerateInput, PlanInput, StepResult
from backend.src.qa_tools.browser import BrowserNotConfigured, BrowserSession
from backend.src.qa_tools.config import QaToolsConfig


# -- pure logic -------------------------------------------------------------------------------

@pytest.mark.parametrize("msg,kind", [
    ("Error: strict mode violation: getByRole('button') resolved to 2 elements", "locator"),
    ("Test timeout exceeded.\nwaiting for getByLabel('Email')", "locator"),
    ("Error: expect(locator).toHaveText(expected)\nExpected: '$80'\nReceived: '$100'", "assertion"),
    ("net::ERR_CONNECTION_REFUSED", "other"),
    (None, None),
])
def test_classify_error(msg, kind):
    assert lib.classify_error(msg) == kind


def test_budget_checks_before_each_step_and_counts_unknowns():
    b = lib.Budget(1.0)
    b.add(0.6)
    b.check()
    b.add(None)
    b.add(0.5)
    assert b.unknown_steps == 1
    with pytest.raises(lib.BudgetExceeded):
        b.check()


def test_step_cost_prefers_reported_and_never_invents():
    assert lib.step_cost({"costUsd": 0.2}, "m") == (0.2, "reported")
    assert lib.step_cost(None, "m") == (None, "unknown")
    assert lib.step_cost({"inputTokens": 1}, "no-such-model-xyz") == (None, "unknown")


def row(tid, generated=True, passed=True, error=None, **kw):
    return {"test_id": tid, "traceability": [{"type": "chunk", "logical_id": f"REQ-{tid}"}], "generated": generated,
            "passed": passed, "traced": True, "retried": False, "file": f"{tid}.spec.ts", "error": error, **kw}


def backend_with(rows, **extra):
    return {"info": {"model": "m", "auth_mode": "x", "agent": None}, "plan": None, "generate": lib.generate_section(rows),
            "restriction_violations": [], **extra}


def results(**backends):
    return {"run_at": "now", "smoke": False, "budget_usd": 10, "spent_usd": 1.5, "aborted": None, "backends": backends}


def test_generate_section_classifies_failures():
    g = lib.generate_section([
        row("A"), row("B", passed=False, error="strict mode violation: getByRole"),
        row("C", passed=False, error="Expected: 1\nReceived: 2", passed_on_rerun=True), row("D", generated=False, passed=False, error="boom"),
    ])
    s = g["summary"]
    assert (s["cards_attempted"], s["specs_passed"], s["locator_failures"], s["assertion_failures"],
            s["passed_on_rerun"], s["generation_errors"]) == (4, 1, 1, 1, 1, 1)


def test_gate_floor_and_relative_to_api():
    api = backend_with([row(f"T{i}") for i in range(5)])
    one_worse = backend_with([row("T0", passed=False, error="x")] + [row(f"T{i}") for i in range(1, 5)])
    two_worse = backend_with([row("T0", passed=False, error="x"), row("T1", passed=False, error="x")] + [row(f"T{i}") for i in range(2, 5)])
    v = lib.verdicts(results(api=api, acp=one_worse, headless=two_worse))
    assert v["api"]["generate"][0] == "PASS" and v["acp"]["generate"][0] == "PASS"
    assert v["headless"]["generate"][0] == "FAIL"  # 0.6 < 0.8 floor and 2 cards worse
    assert any("worse" in r for r in v["headless"]["generate"][1])


def test_gate_compares_only_cards_both_generated_and_credits_improvements():
    api = backend_with([row("T0", passed=False, error="x"), row("T1"), row("T2")])
    sub = backend_with([row("T0"), row("T1")])  # 2-card subset, better than api on T0
    v = lib.verdicts(results(api=api, headless=sub))
    assert v["headless"]["generate"][0] == "PASS"


def test_restriction_violation_fails_safety_regardless_of_pass_rate():
    b = backend_with([row("T0")], restriction_violations=["not restricted to qa-tools (extra tool: Bash)"])
    assert lib.verdicts(results(acp=b))["acp"]["safety"][0] == "FAIL"


def test_plan_section_counts_errors_as_gate_failures():
    p = lib.plan_section([{"name": "checkout", "error": "AuthExpiredError: expired", "seconds": 1, "tokens": 0, "cost_usd": None}])
    assert p["gate_failures"] and "errored" in p["gate_failures"][-1]


def test_report_has_every_section_and_labels_smoke_and_abort():
    r = results(api=backend_with([row("T0")]), acp=backend_with([row("T0", passed=False, error="expect(x)\nExpected: 1", tool_calls=3, denied=1)]))
    r["smoke"], r["aborted"] = True, "budget of $10 reached (spent $10.01)"
    md = lib.render_markdown(r)
    for s in ("## Verdicts", "## Plan", "## Generate", "### Per card", "## Agent safety", "smoke run", "Stopped early", "fail (assertion)"):
        assert s in md
    assert "| `acp` |" in md


# -- harness pieces -----------------------------------------------------------------------------

def test_generate_scope_parsing():
    assert harness.parse_generate_scope("api=all,acp=all,headless-claude=4", ["api", "headless-claude"]) == {"api": None, "headless-claude": 4}
    for bad in ("nope=all", "api=0", "api=x"):
        with pytest.raises(SystemExit):
            harness.parse_generate_scope(bad, ["api"])


class StubBackend:
    def __init__(self, fail=None, cost=0.4):
        self.fail, self.cost = fail, cost

    async def generate(self, inp):
        if self.fail:
            raise RuntimeError(self.fail)
        prov = SimpleNamespace(model_id="stub-model", tool_call_count=2, denied_tool_requests=1)
        return StepResult("// Source AC: REQ-1\ntest('x')", prov, {"totalTokens": 50, "costUsd": self.cost})


async def test_run_generate_records_metadata_violation_and_budget_stop(tmp_path):
    _, cards, registry = harness._load_inputs_golden(None)
    budget = lib.Budget(0.5)
    out = await harness.run_generate("acp", StubBackend(), cards[:3], registry, "http://x", tmp_path / "s.json", harness.ApiCost(), budget, tmp_path)
    assert len(out["rows"]) == 2 and out["stopped"]  # 0.4 + 0.4 >= 0.5 stops before the third
    r = out["rows"][0]
    assert (r["generated"], r["tool_calls"], r["denied"], r["tokens"], r["cost_source"], r["model"]) == (True, 2, 1, 50, "reported", "stub-model")
    assert (tmp_path / r["file"]).exists()

    err = await harness.run_generate("acp", StubBackend(fail="the agent session is not restricted to qa-tools (extra: Bash)"),
                                     cards[:1], registry, "http://x", tmp_path / "s.json", harness.ApiCost(), lib.Budget(5), tmp_path)
    assert err["rows"][0]["generated"] is False and "not restricted" in err["rows"][0]["violation"]


async def test_run_plan_error_is_a_result_not_a_crash():
    class Boom:
        async def plan(self, inp):
            raise RuntimeError("expired")

    case = {"name": "c", "feature_area": "f", "doc_version": "1", "chunks": [], "bugs": []}
    out = await harness.run_plan("acp", Boom(), [case], harness.ApiCost(), lib.Budget(5))
    assert out["cases"][0]["error"].startswith("RuntimeError") and out["gate_failures"]


# -- the source hooks ------------------------------------------------------------------------------

class Recording(AgentStepBackend):
    id = "acp"
    plan_timeout_s = generate_timeout_s = 1
    run_dir_base = ""

    def __init__(self):
        self.calls = []

    async def _run_step(self, step, prompt_text, template, **kw):
        self.calls.append((step, prompt_text, kw))
        raise RuntimeError("stop")  # we only look at what was passed in


async def test_plan_context_override_skips_retrieval(monkeypatch):
    async def no_retrieval(*a, **k):
        raise AssertionError("retrieval must not run when a context is given")

    monkeypatch.setattr("backend.src.knowledge.retrieval.retrieve_for_planning", no_retrieval)
    b = Recording()
    ctx = {"chunks": [{"id": "g1", "logical_id": "REQ-aaaaaa", "display_ref": "d p1", "content": "MARKER-TEXT"}], "bugs": []}
    with pytest.raises(RuntimeError, match="stop"):
        await b.plan(PlanInput(session=None, tenant_id="t", feature_area="f", doc_version="1", context=ctx))
    assert "MARKER-TEXT" in b.calls[0][1]


async def test_generate_passes_storage_state_to_the_step():
    b = Recording()
    with pytest.raises(RuntimeError):
        await b.generate(GenerateInput(tenant_id="t", test_card={"test_id": "TC-1", "title": "x"}, registry=SimpleNamespace(to_dict=dict, pages={}),
                                       base_url="http://app", storage_state_path="/tmp/s.json"))
    assert b.calls[0][2]["storage_state_path"] == "/tmp/s.json"


def test_qa_env_and_config_carry_the_eval_storage_path(tmp_path):
    env = AgentStepBackend.qa_env("generate", tmp_path, "t", base_url="http://app", storage_state_path="/x/s.json")
    assert env["QA_TOOLS_STORAGE_STATE_PATH"] == "/x/s.json"
    assert "QA_TOOLS_STORAGE_STATE_PATH" not in AgentStepBackend.qa_env("plan", tmp_path, "t")
    cfg = QaToolsConfig.from_env({"QA_TOOLS_STEP": "generate", "QA_TOOLS_RUN_DIR": str(tmp_path), **env})
    assert cfg.storage_state_path == Path("/x/s.json")


async def test_browser_still_needs_an_environment_without_the_eval_path():
    with pytest.raises(BrowserNotConfigured):
        await BrowserSession("http://app", "t", None).page()
    with pytest.raises(BrowserNotConfigured):
        await BrowserSession(None, None, None, storage_state_path=Path("/x")).page()  # no base url


async def test_api_backend_uses_a_given_context(monkeypatch):
    seen = {}

    async def fake(tenant, area, version, context):
        seen["ctx"] = context
        return {"cards": []}

    monkeypatch.setattr("backend.src.agents.planner.plan_from_context", fake)
    res = await ApiBackend().plan(PlanInput(session=None, tenant_id="t", feature_area="f", doc_version="1", context={"chunks": [], "bugs": []}))
    assert seen["ctx"] == {"chunks": [], "bugs": []} and res.value == {"cards": []}
