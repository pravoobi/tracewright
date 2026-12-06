"""ApiBackend: the existing provider-key LLM path behind AuthoringBackend.

A thin wrapper. Prompts, retries, safety checks and complete() calls stay in
agents/planner.py and agents/generator/codegen.py; nothing here changes their
behavior."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from backend.src.agents.generator import codegen
from backend.src.agents import planner
from backend.src.authoring.types import (
    BackendInfo,
    GenerateInput,
    HealInput,
    HealProposal,
    PlanInput,
    PlaywrightSpec,
    Provenance,
    StepResult,
    TestPlan,
)
from backend.src.config import settings


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ApiBackend:
    id = "api"

    def _provenance(self, template: str, started_at: str) -> Provenance:
        return Provenance(
            backend="api",
            auth_mode="api_key",
            model_id=settings.planner_model,
            prompt_template_hash=_hash(template),
            started_at=started_at,
            finished_at=_now(),
        )

    async def describe(self) -> BackendInfo:
        return BackendInfo(
            backend="api", auth_mode="api_key", model_id=settings.planner_model,
            prompt_template_hashes={
                "plan": _hash(planner._SYSTEM_PROMPT), "generate": _hash(codegen._CODEGEN_SYSTEM),
            },
        )

    async def plan(self, input: PlanInput) -> StepResult[TestPlan]:
        started = _now()
        if input.context is not None:  # eval: golden context instead of retrieval
            plan = await planner.plan_from_context(
                input.tenant_id, input.feature_area, input.doc_version, input.context
            )
        else:
            plan = await planner.generate_test_plan(
                input.session,
                tenant_id=input.tenant_id,
                feature_area=input.feature_area,
                doc_version=input.doc_version,
                top_k=input.top_k,
            )
        return StepResult(plan, self._provenance(planner._SYSTEM_PROMPT, started))

    async def generate(self, input: GenerateInput) -> StepResult[PlaywrightSpec]:
        started = _now()
        code = await codegen.generate_test_file(
            input.test_card, input.registry, tenant_id=input.tenant_id
        )
        return StepResult(code, self._provenance(codegen._CODEGEN_SYSTEM, started))

    async def heal(self, input: HealInput) -> StepResult[HealProposal]:
        # No heal proposal exists yet: healer._apply_fix is a deliberate stub.
        # heal_test() (classification, escalation, budget) stays the entry point
        # in api/tests.py and is unchanged.
        raise NotImplementedError(
            "Heal proposals are not implemented yet (healer._apply_fix is a stub); "
            "use agents.healer.heal_test for classification and escalation."
        )

    async def dispose(self) -> None:
        return None
