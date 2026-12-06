"""Read-only database access for the developer tools (tenant-scoped)."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select

from backend.src.db.models import Chunk, Environment, TestCard
from backend.src.db.session import async_session_factory

_APPROVED = ["auto_approved", "approved"]


class DbData:
    async def list_requirements(self, tenant_id: str, chunk_type: str | None, limit: int) -> list[dict[str, Any]]:
        stmt = select(Chunk).where(Chunk.tenant_id == uuid.UUID(tenant_id), Chunk.review_status.in_(_APPROVED))
        if chunk_type:
            stmt = stmt.where(Chunk.chunk_type == chunk_type)
        async with async_session_factory() as session:
            rows = (await session.execute(stmt.order_by(Chunk.section_path, Chunk.page_number).limit(limit))).scalars().all()
        return [{"logical_id": c.logical_id, "display_ref": c.display_ref, "chunk_type": c.chunk_type,
                 "section_path": c.section_path, "summary": (c.content or "")[:200]} for c in rows]

    async def list_cards(self, tenant_id: str, approval_status: str | None, limit: int) -> list[dict[str, Any]]:
        stmt = select(TestCard).where(TestCard.tenant_id == uuid.UUID(tenant_id))
        if approval_status:
            stmt = stmt.where(TestCard.approval_status == approval_status)
        async with async_session_factory() as session:
            rows = (await session.execute(stmt.order_by(TestCard.test_id).limit(limit))).scalars().all()
        return [{"test_id": c.test_id, "title": c.title, "priority": c.priority, "test_type": c.test_type,
                 "approval_status": c.approval_status, "tier_sources": c.tier_sources} for c in rows]

    async def environment_url(self, tenant_id: str, name: str) -> str | None | bool:
        """The environment's URL; False if the tenant has no environment of that name."""
        async with async_session_factory() as session:
            env = (await session.execute(
                select(Environment).where(Environment.tenant_id == uuid.UUID(tenant_id), Environment.name == name)
            )).scalars().first()
        return False if env is None else env.url
