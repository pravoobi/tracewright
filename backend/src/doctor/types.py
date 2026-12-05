from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from backend.src.authoring.acp.settings import AcpSettings
from backend.src.authoring.settings import AuthoringSettings

Status = Literal["pass", "warn", "fail"]
REPO_ROOT = Path(__file__).resolve().parents[3]


@dataclass
class CheckResult:
    id: str
    title: str
    status: Status
    message: str
    fix: str | None = None  # shown for warn/fail

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DoctorContext:
    """Everything a check needs, so tests can build one without touching globals."""

    routing: dict[str, str]  # feature -> backend id
    acp: AcpSettings
    authoring: AuthoringSettings
    repo_root: Path = REPO_ROOT
    agent_argv: list[str] | None = None  # tests inject a fake agent command
    config_error: str | None = None
    timeout_s: float = 90.0

    @property
    def acp_routed(self) -> bool:
        return "acp" in self.routing.values()


@dataclass
class Report:
    deployment: str
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(c.status == "fail" for c in self.checks)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "deployment": self.deployment, "checks": [c.to_dict() for c in self.checks]}
