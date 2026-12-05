"""Authoring cache, "plan once, replay" (spec §4.4).

Saves model/agent calls when an authoring step is re-run with unchanged inputs. The key
is a hash of everything that determines the output, so a changed requirement, document
version, environment version, registry, prompt, backend, agent or model is simply a
different key (a miss): staleness needs no separate bookkeeping. A hit still writes an
authoring_runs row (cache_hit, source_run_id), so the audit trail shows the reuse.

Deviations from the spec's key (documented in docs/features/coding-agent-backend.md):
  * "app fingerprint" for specs is the page-object registry hash: the verified model of
    the live app. Per-run accessibility snapshots are not known before the step runs.
  * the plan's requirement fingerprint covers ALL approved acceptance criteria / business
    rules and bugs of the tenant, not just the chunks this plan retrieves (retrieval
    needs an embedding call, defeating the point). It over-invalidates, never under.
  * for agent backends the model is whatever the agent reports at run time; the key can
    only use the model the backend can name up front (None for ACP). Provenance records
    the real one.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.src.authoring.types import BackendInfo
from backend.src.db.models import AuthoringCacheEntry, AuthoringRun, TestCard

_KEY_VERSION = 1


def _digest(parts: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _identity(info: BackendInfo, step: str) -> dict[str, Any]:
    template_step = "generate" if step == "spec" else step
    return {
        "v": _KEY_VERSION,
        "step": step,
        "backend": info.backend,
        "agent": f"{info.agent.name}@{info.agent.version}" if info.agent else None,
        "model": info.model_id,
        "template": info.prompt_template_hashes.get(template_step),
    }


def plan_key(info: BackendInfo, *, feature_area: str, doc_version: str, top_k: int, knowledge: str) -> str:
    return _digest({**_identity(info, "plan"), "feature_area": feature_area,
                    "doc_version": doc_version, "top_k": top_k, "knowledge": knowledge})


def spec_key(info: BackendInfo, *, test_card: dict[str, Any], registry: Any, code_version: str | None) -> str:
    return _digest({**_identity(info, "spec"), "card": test_card,
                    "registry": registry.to_dict(), "code_version": code_version})


_CHUNKS_FP = text(
    """SELECT md5(coalesce(string_agg(logical_id || ':' || md5(content), ',' ORDER BY logical_id), ''))
       FROM chunks WHERE tenant_id = :t AND review_status IN ('auto_approved', 'approved')
       AND chunk_type IN ('acceptance_criterion', 'business_rule')"""
)
_BUGS_FP = text(
    """SELECT md5(coalesce(string_agg(
           coalesce(external_id, '') || ':' || md5(coalesce(title, '') || '|' || coalesce(severity, '') || '|'
           || coalesce(component, '') || '|' || coalesce(root_cause, '') || '|' || coalesce(fix_version, '')),
           ',' ORDER BY id), ''))
       FROM bugs WHERE tenant_id = :t"""
)


async def knowledge_fingerprint(session: AsyncSession, tenant_id: str) -> str:
    """What the planner can read for this tenant, as one hash. Any change to an approved
    requirement or a bug changes it."""
    t = uuid.UUID(tenant_id)
    chunks = (await session.execute(_CHUNKS_FP, {"t": t})).scalar_one()
    bugs = (await session.execute(_BUGS_FP, {"t": t})).scalar_one()
    return _digest({"chunks": chunks, "bugs": bugs})


async def lookup(session: AsyncSession, tenant_id: str, step: str, key: str) -> AuthoringCacheEntry | None:
    return await session.scalar(
        select(AuthoringCacheEntry).where(
            AuthoringCacheEntry.tenant_id == uuid.UUID(tenant_id),
            AuthoringCacheEntry.step == step,
            AuthoringCacheEntry.cache_key == key,
        )
    )


async def existing_card_ids(session: AsyncSession, tenant_id: str, ids: list[str]) -> list[str]:
    """Which of a cached plan's cards still exist: a plan whose cards were deleted is not
    reusable (we would hand back ids that point at nothing)."""
    if not ids:
        return []
    rows = await session.scalars(
        select(TestCard.id).where(TestCard.tenant_id == uuid.UUID(tenant_id), TestCard.id.in_([uuid.UUID(i) for i in ids]))
    )
    return [str(i) for i in rows]


async def store(
    session: AsyncSession, tenant_id: str, step: str, subject: str, key: str,
    value: dict[str, Any], run_id: uuid.UUID, card_ids: list[str] | None = None,
) -> None:
    """Keep only the latest entry per (tenant, step, subject)."""
    tid = uuid.UUID(tenant_id)
    await session.execute(
        delete(AuthoringCacheEntry).where(
            AuthoringCacheEntry.tenant_id == tid, AuthoringCacheEntry.step == step,
            AuthoringCacheEntry.subject == subject,
        )
    )
    session.add(AuthoringCacheEntry(
        tenant_id=tid, step=step, subject=subject, cache_key=key, value=value,
        card_ids=card_ids or [], run_id=run_id,
    ))
    await session.flush()


async def record_hit(
    session: AsyncSession, entry: AuthoringCacheEntry, *, subject: str,
    doc_version: str | None = None, environment_id: str | None = None,
) -> AuthoringRun | None:
    """Count the hit and add a provenance row for it: same backend/agent/model/hashes as
    the run that produced the output, cache_hit=true, source_run_id pointing at it, no
    new transcript, no tool calls. None if the source run is gone (treat as a miss)."""
    source = await session.get(AuthoringRun, entry.run_id)
    if source is None:
        return None
    now = datetime.now(timezone.utc)
    entry.hit_count = (entry.hit_count or 0) + 1
    entry.last_hit_at = now
    run = AuthoringRun(
        id=uuid.uuid4(), tenant_id=entry.tenant_id, step=source.step, subject=subject,
        backend=source.backend, auth_mode=source.auth_mode, agent_name=source.agent_name,
        agent_version=source.agent_version, model_id=source.model_id,
        prompt_template_hash=source.prompt_template_hash, output_hash=source.output_hash,
        transcript_hash=None, transcript_ref=None, tool_call_count=0, denied_tool_requests=0,
        cache_hit=True, source_run_id=source.id,
        doc_version=doc_version if doc_version is not None else source.doc_version,
        environment_id=uuid.UUID(environment_id) if environment_id else source.environment_id,
        started_at=now, finished_at=now,
    )
    session.add(run)
    await session.flush()
    return run
