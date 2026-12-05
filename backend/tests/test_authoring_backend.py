"""Phase 1: AuthoringBackend interface + ApiBackend delegation. No model calls."""
from __future__ import annotations

import pytest
from backend.src.agents import planner
from backend.src.agents.generator import codegen
from backend.src.authoring import router
from backend.src.authoring.api_backend import ApiBackend
from backend.src.authoring.types import (
    AuthoringBackend,
    BackendUnavailableError,
    GenerateInput,
    HealInput,
    PlanInput,
)
from backend.src.config import settings


def test_api_backend_satisfies_protocol():
    assert isinstance(ApiBackend(), AuthoringBackend)


async def test_describe_reports_api_key_auth():
    info = await ApiBackend().describe()
    assert info.backend == "api"
    assert info.auth_mode == "api_key"
    assert info.model_id == settings.planner_model


async def test_plan_delegates_and_fills_provenance(monkeypatch):
    seen = {}
    plan = {"test_cards": [{"test_id": "TC-1"}], "coverage_gaps": [], "clarification_flags": []}

    async def fake_generate_test_plan(session, tenant_id, feature_area, doc_version, top_k):
        seen.update(session=session, tenant_id=tenant_id, feature_area=feature_area,
                    doc_version=doc_version, top_k=top_k)
        return plan

    monkeypatch.setattr(planner, "generate_test_plan", fake_generate_test_plan)
    result = await ApiBackend().plan(
        PlanInput(session="SESSION", tenant_id="t1", feature_area="checkout", doc_version="2.4", top_k=7)
    )
    assert result.value is plan  # same object: no behavior change
    assert seen == {"session": "SESSION", "tenant_id": "t1", "feature_area": "checkout",
                    "doc_version": "2.4", "top_k": 7}
    p = result.provenance
    assert (p.backend, p.auth_mode, p.cache_hit) == ("api", "api_key", False)
    assert p.model_id == settings.planner_model
    assert len(p.prompt_template_hash) == 64
    assert p.transcript_hash is None
    assert p.approved_by is None  # only the HITL checkpoint fills this
    assert p.started_at <= p.finished_at


async def test_generate_delegates_and_propagates_errors(monkeypatch):
    async def fake_generate_test_file(card, registry, tenant_id):
        assert (card, registry, tenant_id) == ({"test_id": "TC-1"}, "REG", "t1")
        return "// spec"

    monkeypatch.setattr(codegen, "generate_test_file", fake_generate_test_file)
    inp = GenerateInput(tenant_id="t1", test_card={"test_id": "TC-1"}, registry="REG")
    result = await ApiBackend().generate(inp)
    assert result.value == "// spec"
    assert result.provenance.prompt_template_hash != ""

    async def unsafe(card, registry, tenant_id):
        raise codegen.UnsafeGeneratedCodeError("nope")

    monkeypatch.setattr(codegen, "generate_test_file", unsafe)
    with pytest.raises(codegen.UnsafeGeneratedCodeError):
        await ApiBackend().generate(inp)


async def test_prompt_template_hash_differs_per_step(monkeypatch):
    async def fp(*a, **k):
        return {"test_cards": [], "coverage_gaps": [], "clarification_flags": []}

    async def fg(*a, **k):
        return ""

    monkeypatch.setattr(planner, "generate_test_plan", fp)
    monkeypatch.setattr(codegen, "generate_test_file", fg)
    b = ApiBackend()
    plan = await b.plan(PlanInput(session=None, tenant_id="t", feature_area="f", doc_version="1"))
    spec = await b.generate(GenerateInput(tenant_id="t", test_card={}, registry=None))
    assert plan.provenance.prompt_template_hash != spec.provenance.prompt_template_hash


async def test_heal_is_not_implemented():
    with pytest.raises(NotImplementedError):
        await ApiBackend().heal(HealInput(session=None, test_result_id="x"))


def test_router_defaults_to_api():
    for feature in ("plan", "generate", "heal"):
        assert router.get_backend(feature).id == "api"


@pytest.mark.parametrize("value", ["bogus"])
def test_router_rejects_unavailable_backends(monkeypatch, value):
    monkeypatch.setattr(settings, "authoring_plan_backend", value)
    with pytest.raises(BackendUnavailableError):
        router.get_backend("plan")


@pytest.mark.parametrize("backend_id", ["acp", "headless-claude"])
def test_router_serves_agent_backends_for_plan_and_generate_but_not_heal(monkeypatch, backend_id):
    monkeypatch.setattr(router, "_acp_backend", None)
    monkeypatch.setattr(router, "_headless_backend", None)
    for feature in ("plan", "generate", "heal"):
        monkeypatch.setattr(settings, f"authoring_{feature}_backend", backend_id)
    assert router.get_backend("plan").id == backend_id
    assert router.get_backend("generate") is router.get_backend("plan")  # one shared instance
    with pytest.raises(BackendUnavailableError):
        router.get_backend("heal")
