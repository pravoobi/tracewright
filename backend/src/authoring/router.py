"""Per-feature backend routing, next to the existing per-feature model routing."""
from __future__ import annotations

from typing import Literal

from backend.src.authoring.api_backend import ApiBackend
from backend.src.authoring.types import AuthoringBackend, BackendUnavailableError
from backend.src.config import settings

Feature = Literal["plan", "generate", "heal"]

_api_backend = ApiBackend()
_acp_backend: AuthoringBackend | None = None
_headless_backend: AuthoringBackend | None = None


def routed_backend_id(feature: Feature) -> str:
    return {
        "plan": settings.authoring_plan_backend,
        "generate": settings.authoring_generate_backend,
        "heal": settings.authoring_heal_backend,
    }[feature]


def unavailable_reason(feature: Feature, backend_id: str) -> str | None:
    """Why `backend_id` cannot serve `feature` (None = it can). Shared with `qa doctor`."""
    if backend_id == "api":
        return None
    if backend_id in ("acp", "headless-claude"):
        if feature == "heal":
            return f"authoring.heal.backend={backend_id!r} is not available: heal proposals are not implemented yet."
        return None
    return f"Unknown authoring backend {backend_id!r} for {feature!r}; expected 'api', 'acp' or 'headless-claude'."


def get_backend(feature: Feature) -> AuthoringBackend:
    global _acp_backend, _headless_backend
    backend_id = routed_backend_id(feature)
    reason = unavailable_reason(feature, backend_id)
    if reason:
        raise BackendUnavailableError(reason)
    if backend_id == "api":
        return _api_backend
    if backend_id == "headless-claude":
        if _headless_backend is None:
            from backend.src.authoring.headless.backend import HeadlessClaudeBackend

            _headless_backend = HeadlessClaudeBackend()
        return _headless_backend
    if _acp_backend is None:
        from backend.src.authoring.acp.backend import AcpBackend

        _acp_backend = AcpBackend()
    return _acp_backend
