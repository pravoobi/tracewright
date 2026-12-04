"""Per-feature backend routing, next to the existing per-feature model routing."""
from __future__ import annotations

from typing import Literal

from backend.src.authoring.api_backend import ApiBackend
from backend.src.authoring.types import AuthoringBackend, BackendUnavailableError
from backend.src.config import settings

Feature = Literal["plan", "generate", "heal"]

_api_backend = ApiBackend()


def routed_backend_id(feature: Feature) -> str:
    return {
        "plan": settings.authoring_plan_backend,
        "generate": settings.authoring_generate_backend,
        "heal": settings.authoring_heal_backend,
    }[feature]


def get_backend(feature: Feature) -> AuthoringBackend:
    backend_id = routed_backend_id(feature)
    if backend_id == "api":
        return _api_backend
    if backend_id in ("acp", "headless-claude"):
        raise BackendUnavailableError(
            f"authoring.{feature}.backend={backend_id!r} is not available yet "
            "(AcpBackend lands in Phase 3, HeadlessClaudeBackend in Phase 6); use 'api'."
        )
    raise BackendUnavailableError(
        f"Unknown authoring backend {backend_id!r} for {feature!r}; expected 'api', 'acp' or 'headless-claude'."
    )
