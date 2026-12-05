"""Phase 4a against a real Postgres: the migration, persistence, API handlers and the
audit export. Needs TEST_DATABASE_URL (a database whose name contains "test": the schema
is dropped and recreated). Skipped when unset, e.g. in the DB-less unit-test job."""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.src.api import plans
from backend.src.authoring.types import AgentInfo, Provenance, StepResult
from backend.src.db.models import AuthoringRun, Tenant
from backend.src.db.models import TestCard as CardRow  # alias: pytest would collect a Test* name

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.requires_db,
    pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL is not set"),
]
REPO = Path(__file__).resolve().parents[2]


def _alembic(*args: str) -> None:
    env = {**os.environ, "DATABASE_URL": TEST_DB}
    subprocess.run([sys.executable, "-m", "alembic", "-c", "backend/alembic.ini", *args], cwd=REPO, env=env, check=True, capture_output=True, text=True)


@pytest_asyncio.fixture
async def db():
    assert "test" in TEST_DB.rsplit("/", 1)[-1], "refusing to drop the schema of a non-test database"
    engine = create_async_engine(TEST_DB)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    _alembic("upgrade", "head")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _tenant(session: AsyncSession, name: str) -> str:
    t = Tenant(name=name)
    session.add(t)
    await session.commit()
    return str(t.id)


def _result(plan, **over):
    p = Provenance(
        backend="acp", auth_mode="local_user_cli", prompt_template_hash="p" * 64,
        started_at="2026-12-05T10:00:00+00:00", finished_at="2026-12-05T10:00:20+00:00",
        agent=AgentInfo("claude-agent-acp", "0.114.0"), model_id="claude-sonnet-5-5", transcript_hash="t" * 64, tool_call_count=2,
    )
    for k, v in over.items():
        setattr(p, k, v)
    return StepResult(plan, p)


class _FakeBackend:
    id = "api"  # not cached by default, like the real API backend

    def __init__(self, result):
        self.result = result

    async def plan(self, input):
        return self.result


PLAN = {"test_cards": [{
    "test_id": "TC-001", "title": "Apply a code", "description": "d", "introduced_in_version": "2.4",
    "source_logical_id": "REQ-a1b2c3", "related_logical_ids": [], "regresses_bugs": ["BUG-7"],
    "tier_sources": {"tier": 1, "confidence": 0.9}, "setup_manifest": [],
}], "coverage_gaps": [], "clarification_flags": []}


async def test_migration_upgrades_downgrades_and_upgrades_again(db):
    async def table_exists(name: str) -> bool:
        await db.rollback()  # end the open transaction so the next read is a fresh snapshot
        n = await db.scalar(text("SELECT count(*) FROM information_schema.tables WHERE table_name = :n"), {"n": name})
        return n == 1

    assert await table_exists("authoring_runs") and await table_exists("authoring_cache")
    _alembic("downgrade", "-1")  # 0012: the cache
    assert not await table_exists("authoring_cache") and await table_exists("authoring_runs")
    _alembic("downgrade", "-1")  # 0011: provenance
    assert not await table_exists("authoring_runs")
    _alembic("upgrade", "head")
    assert await table_exists("authoring_runs") and await table_exists("authoring_cache")


async def test_generate_plan_records_provenance_and_the_export_shows_it(db, monkeypatch):
    tenant = await _tenant(db, "acme")
    monkeypatch.setattr(plans, "get_backend", lambda feature: _FakeBackend(_result(PLAN)))
    resp = await plans.generate_plan(tenant, plans.GeneratePlanRequest(feature_area="checkout", doc_version="2.4"), db)
    run = await db.get(AuthoringRun, uuid.UUID(resp["authoring_run_id"]))
    assert (run.step, run.backend, run.model_id, run.subject, run.doc_version) == ("plan", "acp", "claude-sonnet-5-5", "checkout", "2.4")
    card = (await db.scalars(select(CardRow).where(CardRow.tenant_id == uuid.UUID(tenant)))).first()
    assert card.plan_run_id == run.id

    # the HITL checkpoint fills the approver on the card, not on the run
    await db.execute(update(CardRow).where(CardRow.tenant_id == uuid.UUID(tenant)).values(approval_status="approved", approved_by="qa-lead"))
    await db.commit()
    listed = await plans.list_cards(tenant, None, db)
    assert listed[0]["provenance"]["plan"]["agent"]["version"] == "0.114.0" and listed[0]["provenance"]["spec"] is None
    export = await plans.audit_export(tenant, db)
    entry = export["cards"][0]
    assert entry["approved_by"] == "qa-lead" and entry["plan_provenance"]["run_id"] == str(run.id)
    assert {t["logical_id"] for t in entry["traceability"]} == {"REQ-a1b2c3", "BUG-7"}


async def test_export_is_tenant_scoped_and_old_cards_have_null_provenance(db, monkeypatch):
    a, b = await _tenant(db, "a"), await _tenant(db, "b")
    monkeypatch.setattr(plans, "get_backend", lambda feature: _FakeBackend(_result(PLAN)))
    await plans.generate_plan(a, plans.GeneratePlanRequest(feature_area="x", doc_version="1"), db)
    db.add(CardRow(tenant_id=uuid.UUID(b), test_id="TC-OLD", title="old", description="d", introduced_in_version="1", tier_sources={"tier": 1}))
    await db.commit()
    ea, eb = await plans.audit_export(a, db), await plans.audit_export(b, db)
    assert [c["test_id"] for c in ea["cards"]] == ["TC-001"]
    assert [c["test_id"] for c in eb["cards"]] == ["TC-OLD"] and eb["cards"][0]["plan_provenance"] is None
