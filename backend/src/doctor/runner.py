from __future__ import annotations

from backend.src.authoring.acp.settings import AcpSettings
from backend.src.authoring.headless.settings import HeadlessSettings
from backend.src.authoring.settings import AuthoringSettings
from backend.src.doctor import acp_preflight, checks, headless_preflight
from backend.src.doctor.types import CheckResult, DoctorContext, Report
from pydantic import ValidationError


def build_context() -> DoctorContext:
    """Read settings the way the server does. A bad value becomes a failed `config` check
    instead of a traceback."""
    error: str | None = None
    try:
        from backend.src.config import Settings

        s = Settings()
        routing = {"plan": s.authoring_plan_backend, "generate": s.authoring_generate_backend,
                   "heal": s.authoring_heal_backend}
        acp, authoring, headless = AcpSettings(), AuthoringSettings(), HeadlessSettings()
    except ValidationError as e:
        error = "; ".join(f"{'.'.join(map(str, d['loc']))}: {d['msg']}" for d in e.errors())[:300]
        routing, acp, authoring = {}, AcpSettings.model_construct(), AuthoringSettings.model_construct()
        headless = HeadlessSettings.model_construct()
    return DoctorContext(routing=routing, acp=acp, authoring=authoring, headless=headless, config_error=error)


async def run_doctor(ctx: DoctorContext) -> Report:
    report = Report(deployment=ctx.authoring.deployment)
    out: list[CheckResult] = [
        checks.check_config(ctx),
        *checks.check_routing(ctx),
        checks.check_node(ctx),
        checks.check_scaffold(ctx),
        checks.check_dev_mcp(ctx),
        await checks.check_browsers(ctx),
        *checks.check_auth_mode(ctx),
        await checks.check_qa_tools_server(ctx),
        *await acp_preflight.check_acp_agent(ctx),
        *await headless_preflight.check_headless(ctx),
    ]
    report.checks = out
    return report
