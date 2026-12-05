"""Phase 2: qa-tools handlers and submit_* schemas. No model calls, no database."""
from __future__ import annotations

import json
from copy import deepcopy

import pytest

from backend.src.agents.generator import codegen
from backend.src.qa_tools.config import ConfigError, QaToolsConfig
from backend.src.qa_tools.schemas import HealSubmission, PlanSubmission
from backend.src.qa_tools.tools import QaTools, ToolRejected


def _card(**over):
    card = {
        "test_id": "TC-001", "title": "Apply a valid code", "description": "Apply SAVE10 at checkout",
        "preconditions": "cart has items", "setup_manifest": [{"type": "user", "role": "member", "source": "document"}],
        "test_type": "functional", "priority": "P1", "source_ac": "A valid code reduces the total",
        "source_logical_id": "REQ-a1b2c3", "related_logical_ids": [], "regresses_bugs": ["BUG-7"],
        "tier_sources": {"tier": 1, "confidence": 0.9}, "needs_clarification": False,
    }
    card.update(over)
    return card


def _plan(**over):
    plan = {"test_cards": [_card()], "coverage_gaps": [], "clarification_flags": []}
    plan.update(over)
    return plan


def _tools(tmp_path, step="plan", **cfg):
    config = QaToolsConfig(step=step, run_dir=tmp_path, tenant_id="t1", **cfg)
    return QaTools(config, fetch_requirement=_fake_fetch)


async def _fake_fetch(tenant_id, logical_id):
    if tenant_id == "t1" and logical_id == "REQ-a1b2c3":
        return {"logical_id": logical_id, "display_ref": "REQ v1 §1", "section_path": "1", "chunk_type": "business_rule", "content": "text"}
    return None


# --- schemas ------------------------------------------------------------

def test_valid_plan_parses():
    assert PlanSubmission.model_validate(_plan()).test_cards[0].priority == "P1"


@pytest.mark.parametrize("mutate,needle", [
    (lambda c: c.pop("title"), "title"),
    (lambda c: c.update(priority="P9"), "priority"),
    (lambda c: c.update(test_type="exploratory"), "test_type"),
    (lambda c: c.update(source_logical_id="REQ-a / REQ-b"), "source_logical_id"),
    (lambda c: c.update(source_logical_id=None), "source_logical_id"),
    (lambda c: c.update(related_logical_ids=["nope"]), "related_logical_ids"),
    (lambda c: c.update(tier_sources={"tier": 1, "confidence": 1.5}), "confidence"),
    (lambda c: c.update(setup_manifest=[{"type": "user"}]), "source"),
    (lambda c: c.update(test_id="../evil"), "test_id"),
    (lambda c: c.update(surprise="x"), "surprise"),
])
async def test_plan_schema_rejections_name_the_field(tmp_path, mutate, needle):
    tools = _tools(tmp_path)
    plan = _plan()
    mutate(plan["test_cards"][0])
    with pytest.raises(ToolRejected) as e:
        await tools.call("submit_plan", plan)
    assert needle in str(e.value)
    assert not tools.submission_path.exists()


async def test_duplicate_test_ids_rejected(tmp_path):
    tools = _tools(tmp_path)
    with pytest.raises(ToolRejected, match="duplicate test_id"):
        await tools.call("submit_plan", _plan(test_cards=[_card(), _card()]))


async def test_wrong_type_and_extra_top_level_field_rejected(tmp_path):
    tools = _tools(tmp_path)
    with pytest.raises(ToolRejected):
        await tools.call("submit_plan", {"test_cards": "not a list"})
    with pytest.raises(ToolRejected, match="Extra inputs"):
        await tools.call("submit_plan", _plan(bogus=1))


# --- submit / retry / lock behaviour ---------------------------------------

async def test_valid_plan_is_written_atomically(tmp_path):
    tools = _tools(tmp_path)
    assert await tools.call("submit_plan", _plan()) == {"accepted": True}
    doc = json.loads(tools.submission_path.read_text(encoding="utf-8"))
    assert doc["tool"] == "submit_plan" and doc["step"] == "plan"
    assert doc["value"]["test_cards"][0]["source_logical_id"] == "REQ-a1b2c3"
    assert not list(tmp_path.glob("*.tmp"))


async def test_two_retries_then_lock(tmp_path):
    tools = _tools(tmp_path)  # max_retries=2: 1 attempt + 2 retries
    bad = _plan(test_cards=[_card(priority="P9")])
    with pytest.raises(ToolRejected, match="2 retries left"):
        await tools.call("submit_plan", bad)
    with pytest.raises(ToolRejected, match="1 retry left"):
        await tools.call("submit_plan", bad)
    with pytest.raises(ToolRejected, match="No retries left"):
        await tools.call("submit_plan", bad)
    # locked: even a valid plan is refused, and nothing was written
    with pytest.raises(ToolRejected, match="too many invalid"):
        await tools.call("submit_plan", _plan())
    assert not tools.submission_path.exists()


async def test_valid_submission_after_a_retry_is_accepted(tmp_path):
    tools = _tools(tmp_path)
    with pytest.raises(ToolRejected):
        await tools.call("submit_plan", _plan(test_cards=[_card(priority="P9")]))
    await tools.call("submit_plan", _plan())
    assert tools.submission_path.exists()


async def test_only_one_accepted_submission(tmp_path):
    tools = _tools(tmp_path)
    await tools.call("submit_plan", _plan())
    with pytest.raises(ToolRejected, match="already accepted"):
        await tools.call("submit_plan", _plan())


async def test_submit_for_another_step_is_refused(tmp_path):
    tools = _tools(tmp_path, step="plan")
    with pytest.raises(ToolRejected, match="not available in a 'plan' step"):
        await tools.call("submit_spec", {"test_id": "TC-1", "code": "x"})
    assert not tools.submission_path.exists()


async def test_calls_are_logged(tmp_path):
    tools = _tools(tmp_path)
    with pytest.raises(ToolRejected):
        await tools.call("submit_plan", {"test_cards": 1})
    await tools.call("read_requirement", {"logical_id": "REQ-a1b2c3"})
    lines = [json.loads(l) for l in (tmp_path / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(l["tool"], l["ok"]) for l in lines] == [("submit_plan", False), ("read_requirement", True)]


async def test_unknown_tool_and_bad_arguments(tmp_path):
    tools = _tools(tmp_path)
    with pytest.raises(ToolRejected, match="unknown tool"):
        await tools.call("bash", {"command": "ls"})
    with pytest.raises(ToolRejected, match="bad arguments"):
        await tools.call("read_requirement", {"wrong": "x"})


# --- submit_spec gates ---------------------------------------------------

GOOD_SPEC = (
    "import { test, expect } from '../fixtures/authenticated-cart.fixture';\n"
    "import { CartPage } from '../page-objects/CartPage';\n"
    "test('x', async ({ page }) => { const cartPage = new CartPage(page); expect(1).toBe(1); });\n"
)


def _registry(tmp_path):
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({"CartPage": {"url_pattern": "/cart", "locators": {"total": "page.getByTestId('t')"}}}), encoding="utf-8")
    return path


def _spec_tools(tmp_path):
    return _tools(tmp_path, step="generate", registry_path=_registry(tmp_path))


async def test_spec_accepted_and_fences_stripped(tmp_path, monkeypatch):
    monkeypatch.setattr(codegen, "typecheck_generated", lambda code: [])
    monkeypatch.setattr(codegen, "available_fixtures", lambda: ["authenticated-cart.fixture"])
    tools = _spec_tools(tmp_path)
    await tools.call("submit_spec", {"test_id": "TC-001", "code": f"```typescript\n{GOOD_SPEC}```"})
    doc = json.loads(tools.submission_path.read_text(encoding="utf-8"))
    assert doc["value"]["code"].startswith("import { test") and "```" not in doc["value"]["code"]


@pytest.mark.parametrize("code,needle", [
    (GOOD_SPEC.replace("expect(1).toBe(1);", "require('child_process');"), "unsafe code"),
    (GOOD_SPEC.replace("CartPage }", "GhostPage }").replace("/CartPage'", "/GhostPage'"), "import points at nothing"),
    (GOOD_SPEC.replace("expect(1)", "cartPage.invented; expect(1)"), "CartPage.invented"),
])
async def test_spec_gates_reject(tmp_path, monkeypatch, code, needle):
    monkeypatch.setattr(codegen, "typecheck_generated", lambda c: [])
    monkeypatch.setattr(codegen, "available_fixtures", lambda: ["authenticated-cart.fixture"])
    tools = _spec_tools(tmp_path)
    with pytest.raises(ToolRejected, match=needle):
        await tools.call("submit_spec", {"test_id": "TC-001", "code": code})
    assert not tools.submission_path.exists()


async def test_spec_typescript_errors_are_returned(tmp_path, monkeypatch):
    monkeypatch.setattr(codegen, "typecheck_generated", lambda c: ["Cannot find name 'attempe'."])
    monkeypatch.setattr(codegen, "available_fixtures", lambda: ["authenticated-cart.fixture"])
    tools = _spec_tools(tmp_path)
    with pytest.raises(ToolRejected, match="attempe"):
        await tools.call("submit_spec", {"test_id": "TC-001", "code": GOOD_SPEC})


async def test_spec_schema_rejects_empty_code_and_bad_id(tmp_path):
    tools = _spec_tools(tmp_path)
    with pytest.raises(ToolRejected, match="code"):
        await tools.call("submit_spec", {"test_id": "TC-001", "code": ""})
    with pytest.raises(ToolRejected, match="test_id"):
        await tools.call("submit_spec", {"test_id": "a/b", "code": "x"})


# --- submit_heal (provisional schema) -----------------------------------

def _heal(**over):
    h = {"test_result_id": "r1", "failure_type": "locator", "rationale": "button renamed",
         "changes": [{"file": "page-objects/CartPage.ts", "old_str": "Apply", "new_str": "Apply code"}],
         "outcome_check": "total still asserted"}
    h.update(over)
    return h


def test_heal_schema_rules():
    HealSubmission.model_validate(_heal())
    HealSubmission.model_validate(_heal(failure_type="logic", changes=[], outcome_check=""))
    for bad in (
        _heal(failure_type="logic"),                       # logic failures are never healed
        _heal(changes=[]),                                 # a heal needs a change
        _heal(outcome_check=""),                           # outcome must be re-verified
        _heal(failure_type="flaky"),
        _heal(changes=[{"file": "../../etc/passwd", "old_str": "a", "new_str": "b"}]),
        _heal(changes=[{"file": "/abs/path.ts", "old_str": "a", "new_str": "b"}]),
    ):
        with pytest.raises(Exception):
            HealSubmission.model_validate(bad)


# --- read_requirement ---------------------------------------------------

async def test_read_requirement_is_tenant_scoped(tmp_path):
    tools = _tools(tmp_path)
    assert (await tools.call("read_requirement", {"logical_id": "REQ-a1b2c3"}))["content"] == "text"
    with pytest.raises(ToolRejected, match="no approved requirement"):
        await tools.call("read_requirement", {"logical_id": "REQ-zzz"})
    with pytest.raises(ToolRejected):
        await tools.call("read_requirement", {"logical_id": "DROP TABLE"})
    other = QaTools(QaToolsConfig(step="plan", run_dir=tmp_path / "o", tenant_id="t2"), fetch_requirement=_fake_fetch)
    with pytest.raises(ToolRejected):
        await other.call("read_requirement", {"logical_id": "REQ-a1b2c3"})


# --- live-app tools with a fake page ------------------------------------

class _Loc:
    def __init__(self, n): self.n, self.filled, self.clicked = n, None, 0
    async def count(self): return self.n
    async def fill(self, v, timeout=None): self.filled = v
    async def click(self, timeout=None): self.clicked += 1


class _Page:
    url = "http://app.test/cart"
    def __init__(self, counts): self.counts, self.locs = counts, {}
    def _loc(self, key):
        return self.locs.setdefault(key, _Loc(self.counts.get(key, 0)))
    def get_by_role(self, role, name=None): return self._loc(("role", role, name))
    def get_by_test_id(self, t): return self._loc(("testid", t))
    def locator(self, css): return self._loc(("css", css))
    async def wait_for_load_state(self, *a, **k): pass
    async def goto(self, url, wait_until=None): self.url = url
    async def title(self): return "Cart"


class _FakeBrowser:
    def __init__(self, page): self._page = page
    def url_ok(self, url): return url.startswith("http://app.test/")
    async def page(self): return self._page
    async def close(self): pass


def _live(tmp_path, counts):
    page = _Page(counts)
    cfg = QaToolsConfig(step="generate", run_dir=tmp_path, tenant_id="t1")
    return QaTools(cfg, browser=_FakeBrowser(page)), page


async def test_verify_locator_wraps_the_ladder(tmp_path):
    tools, _ = _live(tmp_path, {("role", "button", "Apply"): 1})
    res = await tools.call("verify_locator", {"description": "apply", "role": "button", "name": "Apply"})
    assert res["verified"] and res["strategy"] == "role" and res["locator_code"] == 'page.getByRole("button", { name: "Apply" })'
    ambiguous, _ = _live(tmp_path / "b", {("role", "button", "Apply"): 2, ("testid", "apply"): 1})
    res = await ambiguous.call("verify_locator", {"description": "apply", "role": "button", "name": "Apply", "testid": "apply"})
    assert res["strategy"] == "testid"  # falls down the ladder, never returns the ambiguous one
    none, _ = _live(tmp_path / "c", {})
    res = await none.call("verify_locator", {"description": "ghost", "role": "button", "name": "Nope"})
    assert res["verified"] is False and res["locator_code"] == ""
    with pytest.raises(ToolRejected, match="at least one"):
        await none.call("verify_locator", {"description": "x"})


async def test_perform_action_fill_and_click(tmp_path):
    tools, page = _live(tmp_path, {("role", "textbox", "Code"): 1, ("role", "button", "Apply"): 1})
    await tools.call("perform_action", {"action": "fill", "role": "textbox", "name": "Code", "value": "SAVE10"})
    await tools.call("perform_action", {"action": "click", "role": "button", "name": "Apply"})
    assert page.locs[("role", "textbox", "Code")].filled == "SAVE10"
    assert page.locs[("role", "button", "Apply")].clicked == 1


@pytest.mark.parametrize("args", [
    {"action": "click", "role": "button", "name": "Place order"},     # destructive
    {"action": "click", "role": "button", "name": "Delete account"},
    {"action": "click", "testid": "sign-out"},
    {"action": "click", "testid": "placeOrder"},
    {"action": "click", "testid": "checkout_complete"},
    {"action": "fill", "role": "textbox", "name": "Code", "value": "<script>alert(1)</script>"},  # not inert text
    {"action": "goto", "url": "http://evil.test"},
    {"action": "hover", "role": "button", "name": "Apply"},
    {"action": "click"},
])
async def test_perform_action_refuses_unsafe_steps(tmp_path, args):
    tools, page = _live(tmp_path, {("role", "button", "Place order"): 1, ("role", "button", "Delete account"): 1})
    with pytest.raises(ToolRejected, match="refused|bad arguments"):
        await tools.call("perform_action", args)
    assert all(l.clicked == 0 and l.filled is None for l in page.locs.values())


async def test_perform_action_needs_exactly_one_target(tmp_path):
    tools, _ = _live(tmp_path, {("role", "button", "Apply"): 2})
    with pytest.raises(ToolRejected, match="exactly one element"):
        await tools.call("perform_action", {"action": "click", "role": "button", "name": "Apply"})


async def test_open_page_is_same_origin_only(tmp_path):
    tools, page = _live(tmp_path, {})
    assert (await tools.call("open_page", {"url": "http://app.test/cart"}))["title"] == "Cart"
    with pytest.raises(ToolRejected, match="origin"):
        await tools.call("open_page", {"url": "http://169.254.169.254/latest"})
    assert page.url == "http://app.test/cart"


async def test_live_tools_report_when_no_environment_is_configured(tmp_path):
    tools = _tools(tmp_path)  # no base_url / environment
    for name, args in (("snapshot_a11y", {}), ("verify_locator", {"description": "d", "role": "button"})):
        with pytest.raises(ToolRejected, match="not configured"):
            await tools.call(name, args)


# --- config ----------------------------------------------------------------

def test_config_from_env(tmp_path):
    cfg = QaToolsConfig.from_env({"QA_TOOLS_STEP": "plan", "QA_TOOLS_RUN_DIR": str(tmp_path), "QA_TOOLS_TENANT_ID": "t"})
    assert (cfg.step, cfg.tenant_id, cfg.max_retries, cfg.base_url) == ("plan", "t", 2, None)
    for env in ({}, {"QA_TOOLS_STEP": "bogus", "QA_TOOLS_RUN_DIR": "x"}, {"QA_TOOLS_STEP": "plan"},
                {"QA_TOOLS_STEP": "plan", "QA_TOOLS_RUN_DIR": "x", "QA_TOOLS_MAX_RETRIES": "-1"}):
        with pytest.raises(ConfigError):
            QaToolsConfig.from_env(env)
