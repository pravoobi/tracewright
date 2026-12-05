"""Persist provenance for AI-authored artifacts (spec §4.5) and build the audit export.

record_run is called by the API layer for EVERY backend (api included), so the audit
trail has no gaps. The transcript (full prompts, tool calls and results) moves to
tenant-scoped object storage; the row keeps its hash and key."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.src.authoring.types import StepResult
from backend.src.db.models import AuthoringRun, TestCard, TraceabilityLink

log = structlog.get_logger()


def output_hash(output: Any) -> str:
    """sha256 of the artifact as persisted: the spec text, or the plan as canonical JSON."""
    text = output if isinstance(output, str) else json.dumps(output, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def _store_transcript(tenant_id: str, run_id: str, local_path: str | None) -> str | None:
    """Upload the local transcript to the tenant's object-store prefix, then drop the
    local copy. On failure keep the local file and say so in the ref."""
    if not local_path or not os.path.exists(local_path):
        return None
    from backend.src.storage.files import authoring_transcript_path, upload_file

    key = authoring_transcript_path(tenant_id, run_id)
    try:
        with open(local_path, "rb") as f:
            data = f.read()
        await asyncio.to_thread(upload_file, key, data, "application/x-ndjson")
    except Exception:
        log.warning("authoring.transcript_upload_failed", run_id=run_id, exc_info=True)
        return f"local:{local_path}"
    try:
        os.remove(local_path)
    except OSError:
        pass
    return key


async def record_run(
    session: AsyncSession,
    tenant_id: str,
    step: str,
    result: StepResult,
    *,
    subject: str | None = None,
    doc_version: str | None = None,
    environment_id: str | None = None,
    output: Any = None,
) -> AuthoringRun:
    """Add (flush, not commit) the provenance row for one step result. `output` is the
    artifact exactly as persisted, when that differs from result.value (e.g. a spec
    after import rebasing)."""
    p = result.provenance
    run_id = uuid.uuid4()
    row = AuthoringRun(
        id=run_id,
        tenant_id=uuid.UUID(tenant_id),
        step=step,
        subject=subject,
        backend=p.backend,
        auth_mode=p.auth_mode,
        agent_name=p.agent.name if p.agent else None,
        agent_version=p.agent.version if p.agent else None,
        model_id=p.model_id,
        prompt_template_hash=p.prompt_template_hash,
        transcript_hash=p.transcript_hash,
        transcript_ref=await _store_transcript(tenant_id, str(run_id), p.transcript_path),
        output_hash=output_hash(result.value if output is None else output),
        tool_call_count=p.tool_call_count,
        denied_tool_requests=p.denied_tool_requests,
        cache_hit=p.cache_hit,
        doc_version=doc_version,
        environment_id=uuid.UUID(environment_id) if environment_id else None,
        started_at=_iso(p.started_at),
        finished_at=_iso(p.finished_at),
    )
    session.add(row)
    await session.flush()
    return row


async def link_plan_run(session: AsyncSession, run_id: uuid.UUID, card_ids: list[str]) -> None:
    if card_ids:
        await session.execute(
            update(TestCard).where(TestCard.id.in_([uuid.UUID(c) for c in card_ids])).values(plan_run_id=run_id)
        )


def run_summary(run: AuthoringRun | None) -> dict[str, Any] | None:
    """The provenance shape shown in the UI and the audit export. None = the artifact
    predates provenance tracking (unknown, not invented)."""
    if run is None:
        return None
    return {
        "run_id": str(run.id),
        "step": run.step,
        "backend": run.backend,
        "agent": {"name": run.agent_name, "version": run.agent_version} if run.agent_name else None,
        "model_id": run.model_id,
        "auth_mode": run.auth_mode,
        "prompt_template_hash": run.prompt_template_hash,
        "transcript_hash": run.transcript_hash,
        "transcript_ref": run.transcript_ref,
        "output_hash": run.output_hash,
        "tool_call_count": run.tool_call_count,
        "denied_tool_requests": run.denied_tool_requests,
        "cache_hit": run.cache_hit,
        "source_run_id": str(run.source_run_id) if run.source_run_id else None,
        "doc_version": run.doc_version,
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat(),
    }


async def _runs_by_id(session: AsyncSession, tenant_id: str, ids: set[uuid.UUID]) -> dict[uuid.UUID, AuthoringRun]:
    if not ids:
        return {}
    rows = await session.scalars(
        select(AuthoringRun).where(AuthoringRun.tenant_id == uuid.UUID(tenant_id), AuthoringRun.id.in_(ids))
    )
    return {r.id: r for r in rows}


async def provenance_for_cards(session: AsyncSession, tenant_id: str, cards: list[TestCard]) -> dict[uuid.UUID, dict[str, Any]]:
    """card.id -> {"plan": summary|None, "spec": summary|None}"""
    ids = {c.plan_run_id for c in cards if c.plan_run_id} | {c.spec_run_id for c in cards if c.spec_run_id}
    runs = await _runs_by_id(session, tenant_id, ids)
    return {
        c.id: {"plan": run_summary(runs.get(c.plan_run_id)), "spec": run_summary(runs.get(c.spec_run_id))}
        for c in cards
    }


async def build_audit_export(session: AsyncSession, tenant_id: str) -> dict[str, Any]:
    """One entry per test card: what it covers, who/what authored it, who approved it."""
    tid = uuid.UUID(tenant_id)
    cards = list((await session.scalars(select(TestCard).where(TestCard.tenant_id == tid).order_by(TestCard.test_id))).all())
    links = (
        await session.scalars(select(TraceabilityLink).where(TraceabilityLink.tenant_id == tid))
    ).all()
    by_card: dict[uuid.UUID, list[dict[str, str]]] = {}
    for link in links:
        by_card.setdefault(link.test_card_id, []).append(
            {"type": link.linked_type, "logical_id": link.linked_logical_id, "reason": link.link_reason}
        )
    prov = await provenance_for_cards(session, tenant_id, cards)
    hits = (
        await session.scalars(
            select(AuthoringRun)
            .where(AuthoringRun.tenant_id == tid, AuthoringRun.cache_hit.is_(True))
            .order_by(AuthoringRun.created_at)
        )
    ).all()
    return {
        "tenant_id": tenant_id,
        "generated_at": datetime.now().astimezone().isoformat(),
        # Times an earlier result was reused instead of calling the backend again.
        "cache_hits": [
            {"run_id": str(h.id), "step": h.step, "subject": h.subject,
             "source_run_id": str(h.source_run_id) if h.source_run_id else None, "at": h.created_at.isoformat()}
            for h in hits
        ],
        "cards": [
            {
                "test_id": c.test_id,
                "title": c.title,
                "introduced_in_version": c.introduced_in_version,
                "approval_status": c.approval_status,
                "approved_by": c.approved_by,
                "approved_at": c.approved_at.isoformat() if c.approved_at else None,
                "edit_count": c.edit_count,
                "heal_count": c.heal_count,
                "traceability": sorted(by_card.get(c.id, []), key=lambda l: (l["type"], l["logical_id"])),
                "spec_path": c.playwright_code_path,
                "plan_provenance": prov[c.id]["plan"],
                "spec_provenance": prov[c.id]["spec"],
            }
            for c in cards
        ],
    }
