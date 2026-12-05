from __future__ import annotations


class AcpError(Exception):
    """Base class for AcpBackend step failures. `run_dir` keeps the transcript."""

    def __init__(self, message: str, run_dir: str | None = None) -> None:
        super().__init__(message)
        self.run_dir = run_dir


class AuthExpiredError(AcpError):
    """The agent's login/session is not valid (ACP -32000 'Authentication required')."""


class StepFailedError(AcpError):
    """The agent finished without an accepted submit_* call (never passed silently)."""


class StepLimitError(AcpError):
    """Wall-clock timeout, tool-call cap or prompt-turn cap exceeded."""


class AcpRpcError(Exception):
    """A JSON-RPC error response from the agent."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"ACP error {code}: {message}")
        self.code = code
        self.message = message


class AcpProcessExited(Exception):
    """The agent process closed its stdout / exited while a request was pending."""


def acp_status(exc: AcpError) -> int:
    """HTTP status for an API caller: 401 login/credentials, 504 limits, 502 otherwise."""
    if isinstance(exc, AuthExpiredError):
        return 401
    if isinstance(exc, StepLimitError):
        return 504
    return 502
