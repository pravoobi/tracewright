"""Phase 4b against a real Postgres: hit/miss behaviour of the authoring cache through the
plan and generate handlers. Counting fake backends stand in for the agent, so "zero agent
calls on a hit" is asserted directly."""
from __future__ import annotations

import copy
import uuid

import pytest
from sqlalchemy import func, select, update

from backend.src.agents.generator.app_model import AppModelRegistry, PageObject
from backend.src.api import generator, plans
from backend.src.authoring import settings as authoring_settings_mod
from backend.src.authoring.types import AgentInfo, BackendInfo, Provenance, StepResult
from backend.src.db.models import (
    AuthoringCacheEntry,
    AuthoringRun,
    Bug,
    Chunk,
    Environment,
    SourceArtifact,
    TraceabilityLink,
)
from backend.src.db.models import TestCard as CardRow  # alias: pytest would collect a Test* name
from backend.tests.test_authoring_provenance_db import PLAN, _result, _tenant, db  # noqa: F401  (db is a fixture)
from backend.tests.test_authoring_provenance_db import TEST_DB

pytestmark = [
    pytest.mark.requires_db,
    pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL is not set"),
]

CODE = "import { test } from '../fixtures/authenticated-cart.fixture';\ntest('x', async () => {});\n"


class CountingBackend:
    """Behaves like an agent backend (cached by default) and counts real calls."""

    def __init__(self, backend_id="acp", plan=PLAN, code=CODE):
        self.id = backend_id
        self.plan_calls = self.generate_calls = 0
        self._plan, self._code = plan, code

    async def describe(self):
        return BackendInfo(
            backend=self.id, auth_mode="local_user_cli", agent=AgentInfo("claude-agent-acp", "0.114.0"),
            prompt_template_hashes={"plan": "p" * 64, "generate": "g" * 64},
        )

    async def plan(self, input):
        self.plan_calls += 1
        return _result(copy.deepcopy(self._plan), backend=self.id)

    async def generate(self, input):
        self.generate_calls += 1
        return _result(self._code, backend=self.id)


def _req(**over):
    return plans.GeneratePlanRequest(**{"feature_area": "checkout", "doc_version": "2.4", **over})


async def _use(monkeypatch, backend):
    monkeypatch.setattr(plans, "get_backend", lambda feature: backend)
    monkeypatch.setattr("backend.src.authoring.router.get_backend", lambda feature: backend)


async def _count(db, model, **where):
    stmt = select(func.count()).select_from(model)
    for k, v in where.items():
        stmt = stmt.where(getattr(model, k) == v)
    return await db.scalar(stmt)


# --- plans -----------------------------------------------------------------------

async def test_second_plan_run_with_unchanged_inputs_makes_zero_backend_calls(db, monkeypatch):
    tenant = await _tenant(db, "acme")
    backend = CountingBackend()
    await _use(monkeypatch, backend)
    first = await plans.generate_plan(tenant, _req(), db)
    second = await plans.generate_plan(tenant, _req(), db)
    assert backend.plan_calls == 1
    assert (first["cache_hit"], second["cache_hit"]) == (False, True)
    assert second["test_card_ids"] == first["test_card_ids"]  # the same cards, not clones
    assert await _count(db, CardRow, tenant_id=uuid.UUID(tenant)) == 1
    assert second["coverage_gaps"] == PLAN["coverage_gaps"]
    # the reuse is on the audit trail: a run row pointing at the original, with no tool calls
    hit = await db.get(AuthoringRun, uuid.UUID(second["authoring_run_id"]))
    assert hit.cache_hit and hit.source_run_id == uuid.UUID(first["authoring_run_id"]) and hit.tool_call_count == 0
    assert (hit.backend, hit.agent_name, hit.model_id) == ("acp", "claude-agent-acp", "claude-sonnet-5-5")
    export = await plans.audit_export(tenant, db)
    assert [h["source_run_id"] for h in export["cache_hits"]] == [first["authoring_run_id"]]
    assert export["cards"][0]["plan_provenance"]["run_id"] == first["authoring_run_id"]  # still the original author
    entry = await db.scalar(select(AuthoringCacheEntry))
    assert entry.hit_count == 1


async def test_changed_document_version_misses_and_replaces_the_entry(db, monkeypatch):
    tenant = await _tenant(db, "acme")
    backend = CountingBackend()
    await _use(monkeypatch, backend)
    await plans.generate_plan(tenant, _req(), db)
    await plans.generate_plan(tenant, _req(doc_version="2.5"), db)
    assert backend.plan_calls == 2
    assert await _count(db, AuthoringCacheEntry, tenant_id=uuid.UUID(tenant)) == 1  # latest per subject only


async def test_changed_requirement_or_bug_misses(db, monkeypatch):
    tenant = await _tenant(db, "acme")
    tid = uuid.UUID(tenant)
    art = SourceArtifact(tenant_id=tid, type="document", filename="r.pdf", version="2.4", storage_path="x")
    db.add(art)
    await db.flush()
    chunk = Chunk(tenant_id=tid, artifact_id=art.id, logical_id="REQ-a1b2c3", chunk_type="business_rule",
                  content="A code reduces the total.", review_status="approved")
    db.add(chunk)
    await db.commit()
    backend = CountingBackend()
    await _use(monkeypatch, backend)
    await plans.generate_plan(tenant, _req(), db)
    await plans.generate_plan(tenant, _req(), db)
    assert backend.plan_calls == 1  # unchanged knowledge: hit
    await db.execute(update(Chunk).where(Chunk.id == chunk.id).values(content="A code reduces the total by 10%."))
    await db.commit()
    await plans.generate_plan(tenant, _req(), db)
    assert backend.plan_calls == 2  # the approved requirement changed
    db.add(Bug(tenant_id=tid, artifact_id=art.id, title="Expired code accepted", severity="Sev2"))
    await db.commit()
    await plans.generate_plan(tenant, _req(), db)
    assert backend.plan_calls == 3  # a new bug changes what the planner reads
    await db.execute(update(Chunk).where(Chunk.id == chunk.id).values(review_status="pending"))
    await db.commit()
    await plans.generate_plan(tenant, _req(), db)
    assert backend.plan_calls == 4  # a requirement leaving the approved set also invalidates


async def test_no_cache_flag_forces_a_fresh_run(db, monkeypatch):
    tenant = await _tenant(db, "acme")
    backend = CountingBackend()
    await _use(monkeypatch, backend)
    await plans.generate_plan(tenant, _req(), db)
    fresh = await plans.generate_plan(tenant, _req(no_cache=True), db)
    assert backend.plan_calls == 2 and fresh["cache_hit"] is False


async def test_deleted_cards_make_the_entry_unusable(db, monkeypatch):
    tenant = await _tenant(db, "acme")
    backend = CountingBackend()
    await _use(monkeypatch, backend)
    first = await plans.generate_plan(tenant, _req(), db)
    cid = uuid.UUID(first["test_card_ids"][0])
    await db.execute(TraceabilityLink.__table__.delete().where(TraceabilityLink.test_card_id == cid))
    await db.execute(CardRow.__table__.delete().where(CardRow.id == cid))
    await db.commit()
    again = await plans.generate_plan(tenant, _req(), db)
    assert backend.plan_calls == 2 and again["cache_hit"] is False and again["test_card_ids"]


async def test_api_backend_is_not_cached_by_default_but_is_with_all(db, monkeypatch):
    tenant = await _tenant(db, "acme")
    backend = CountingBackend(backend_id="api")
    await _use(monkeypatch, backend)
    await plans.generate_plan(tenant, _req(), db)
    await plans.generate_plan(tenant, _req(), db)
    assert backend.plan_calls == 2  # default "agent" mode: the API path is unchanged
    monkeypatch.setattr(authoring_settings_mod.authoring_settings, "cache", "all")
    await plans.generate_plan(tenant, _req(), db)
    await plans.generate_plan(tenant, _req(), db)
    assert backend.plan_calls == 3  # one more real call, then a hit


async def test_cache_is_tenant_scoped(db, monkeypatch):
    a, b = await _tenant(db, "a"), await _tenant(db, "b")
    backend = CountingBackend()
    await _use(monkeypatch, backend)
    await plans.generate_plan(a, _req(), db)
    second = await plans.generate_plan(b, _req(), db)
    assert backend.plan_calls == 2 and second["cache_hit"] is False


# --- specs -----------------------------------------------------------------------

def _registry(locator="page.getByTestId('t')"):
    r = AppModelRegistry()
    r.pages["CartPage"] = PageObject(name="CartPage", url_pattern="/cart", locators={"total": locator})
    return r


async def _approved_card(db, tenant):
    card = CardRow(tenant_id=uuid.UUID(tenant), test_id="TC-001", title="Apply code", description="d",
                   introduced_in_version="2.4", tier_sources={"tier": 1}, setup_manifest=[], approval_status="approved")
    db.add(card)
    await db.flush()
    db.add(TraceabilityLink(tenant_id=uuid.UUID(tenant), test_card_id=card.id, linked_type="chunk",
                            linked_logical_id="REQ-a1b2c3", link_reason="AC coverage"))
    await db.commit()
    return card


async def _generate(db, tenant, card, **body):
    return await generator.generate_card_test(tenant, str(card.id), generator.GenerateRequest(**body), db)


@pytest.fixture
def spec_env(monkeypatch, tmp_path):
    state = {"registry": _registry()}
    monkeypatch.setattr(generator, "_OUTPUT_DIR", str(tmp_path / "tests"))

    async def load_registry(tenant_id, session, environment_id=None):
        return state["registry"]

    monkeypatch.setattr(generator, "_load_registry", load_registry)
    return state


async def test_second_spec_generation_with_unchanged_inputs_makes_zero_backend_calls(db, monkeypatch, spec_env, tmp_path):
    tenant = await _tenant(db, "acme")
    card = await _approved_card(db, tenant)
    backend = CountingBackend()
    await _use(monkeypatch, backend)
    first = await _generate(db, tenant, card)
    (tmp_path / "tests" / str(uuid.UUID(tenant)) / "x").mkdir(parents=True, exist_ok=True)
    second = await _generate(db, tenant, card)
    assert backend.generate_calls == 1
    assert (first["cache_hit"], second["cache_hit"]) == (False, True)
    assert second["code"] == first["code"]
    written = list((tmp_path / "tests" / str(uuid.UUID(tenant))).glob("*.spec.ts"))
    assert len(written) == 1 and written[0].read_text(encoding="utf-8").startswith("import")
    hit = await db.get(AuthoringRun, uuid.UUID(second["authoring_run_id"]))
    assert hit.cache_hit and hit.source_run_id == uuid.UUID(first["authoring_run_id"]) and hit.step == "spec"
    await db.refresh(card)
    assert card.spec_run_id == hit.id  # the card points at the latest run, which says it was a reuse


async def test_spec_misses_when_card_registry_or_environment_version_changes(db, monkeypatch, spec_env):
    tenant = await _tenant(db, "acme")
    card = await _approved_card(db, tenant)
    env = Environment(tenant_id=uuid.UUID(tenant), name="staging", url="http://app.test", code_version="1.0")
    db.add(env)
    await db.commit()
    backend = CountingBackend()
    await _use(monkeypatch, backend)
    env_body = {"environment_id": str(env.id)}
    await _generate(db, tenant, card, **env_body)
    assert (await _generate(db, tenant, card, **env_body))["cache_hit"] is True
    assert backend.generate_calls == 1

    await db.execute(update(CardRow).where(CardRow.id == card.id).values(description="edited by a human"))
    await db.commit()
    assert (await _generate(db, tenant, card, **env_body))["cache_hit"] is False
    assert backend.generate_calls == 2

    spec_env["registry"] = _registry("page.getByTestId('rebuilt')")  # the registry was rebuilt
    assert (await _generate(db, tenant, card, **env_body))["cache_hit"] is False
    assert backend.generate_calls == 3

    await db.execute(update(Environment).where(Environment.id == env.id).values(code_version="1.1"))  # a deployment
    await db.commit()
    assert (await _generate(db, tenant, card, **env_body))["cache_hit"] is False
    assert backend.generate_calls == 4
    assert (await _generate(db, tenant, card, no_cache=True, **env_body))["cache_hit"] is False
    assert backend.generate_calls == 5
