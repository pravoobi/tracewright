"""Pluggable authoring backend: interface and shared types.

Authoring-time AI steps (plan, generate, heal) run behind this interface so the
same pipeline can be served by our API layer (ApiBackend) or, in later phases,
by a coding agent over ACP. See docs/features/coding-agent-backend.md §4.1/§4.5.

Phase 1 keeps StepResult.value as the existing dict/str shapes; schema
validation of agent-submitted values is added with the qa-tools submit_* tools.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Generic, Literal, Protocol, TypeVar, runtime_checkable

BackendId = Literal["api", "acp", "headless-claude"]
AuthMode = Literal["api_key", "bedrock", "vertex", "local_user_cli"]

T = TypeVar("T")

# Existing shapes, unchanged from the pre-interface code paths.
TestPlan = dict[str, Any]  # {"test_cards", "coverage_gaps", "clarification_flags"}
PlaywrightSpec = str  # full .spec.ts source including the metadata header
HealProposal = dict[str, Any]


@dataclass(frozen=True)
class AgentInfo:
    name: str
    version: str


@dataclass(frozen=True)
class BackendInfo:
    backend: BackendId
    auth_mode: AuthMode
    agent: AgentInfo | None = None
    model_id: str | None = None
    # step -> sha256 of the prompt template that step uses (feeds the authoring cache key)
    prompt_template_hashes: dict[str, str] = field(default_factory=dict)


@dataclass
class Provenance:
    """Which backend/agent/model produced an AI-authored artifact (§4.5).

    Persisted from Phase 4; until then it is returned on StepResult only."""

    backend: BackendId
    auth_mode: AuthMode
    prompt_template_hash: str
    started_at: str
    finished_at: str
    agent: AgentInfo | None = None
    model_id: str | None = None
    # None for the api backend: there is no agent transcript to hash.
    transcript_hash: str | None = None
    # Local path of the full agent transcript (kept locally; lineage stores only its hash).
    transcript_path: str | None = None
    tool_call_count: int = 0
    denied_tool_requests: int = 0
    cache_hit: bool = False
    # Filled by the HITL checkpoint, never by the backend.
    approved_by: str | None = None
    approved_at: str | None = None


@dataclass
class StepResult(Generic[T]):
    value: T
    provenance: Provenance
    usage: dict[str, Any] | None = None


@dataclass
class PlanInput:
    session: Any  # AsyncSession; typed loosely to keep this module import-light
    tenant_id: str
    feature_area: str
    doc_version: str
    top_k: int = 15
    # Eval only: a ready {"chunks", "bugs"} context that replaces retrieval (hermetic golden runs).
    context: dict[str, Any] | None = None


@dataclass
class GenerateInput:
    tenant_id: str
    test_card: dict[str, Any]
    registry: Any  # AppModelRegistry
    # Needed by agent backends for the live-app tools; the API path ignores them.
    environment_id: str | None = None
    base_url: str | None = None
    # Eval only: a plaintext storage-state file for the demo app's public seeded login. Production
    # runs use the tenant-encrypted session of environment_id instead.
    storage_state_path: str | None = None


@dataclass
class HealInput:
    session: Any  # AsyncSession
    test_result_id: str
    tenant_id: str | None = None


@runtime_checkable
class AuthoringBackend(Protocol):
    id: BackendId

    async def describe(self) -> BackendInfo: ...

    async def plan(self, input: PlanInput) -> StepResult[TestPlan]: ...

    async def generate(self, input: GenerateInput) -> StepResult[PlaywrightSpec]: ...

    async def heal(self, input: HealInput) -> StepResult[HealProposal]: ...

    async def dispose(self) -> None: ...


class BackendUnavailableError(Exception):
    """A feature is routed to a backend that is not implemented/registered."""
