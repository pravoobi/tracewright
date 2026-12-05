"""Per-feature backend routing, next to the existing per-feature model routing."""
from __future__ import annotations

from typing import Literal

from backend.src.authoring.api_backend import ApiBackend
from backend.src.authoring.types import AuthoringBackend, BackendUnavailableError
from backend.src.config import settings

Feature = Literal["plan", "generate", "heal"]

_api_backend = ApiBackend()
_acp_backend: AuthoringBackend | None = None


def routed_backend_id(feature: Feature) -> str:
    return {
        "plan": settings.authoring_plan_backend,
        "generate": settings.authoring_generate_backend,
        "heal": settings.authoring_heal_backend,
    }[feature]


def get_backend(feature: Feature) -> AuthoringBackend:
    global _acp_backend
    backend_id = routed_backend_id(feature)
    if backend_id == "api":
        return _api_backend
    if backend_id == "acp":
        if feature == "heal":
            raise BackendUnavailableError(
                "authoring.heal.backend='acp' is not available: heal proposals are not implemented yet."
            )
        if _acp_backend is None:
            from backend.src.authoring.acp.backend import AcpBackend

            _acp_backend = AcpBackend()
        return _acp_backend
    if backend_id == "headless-claude":
        raise BackendUnavailableError(
            f"authoring.{feature}.backend='headless-claude' is not available yet "
            "(HeadlessClaudeBackend lands in Phase 6); use 'api' or 'acp'."
        )
    raise BackendUnavailableError(
        f"Unknown authoring backend {backend_id!r} for {feature!r}; expected 'api', 'acp' or 'headless-claude'."
    )
