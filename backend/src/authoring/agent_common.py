"""Shared by the agent-driven backends (AcpBackend, HeadlessClaudeBackend).

Both run a coding agent whose only tools are qa-tools; a step passes only if qa-tools
wrote a schema-valid submission.json. Everything that does not depend on HOW the agent is
driven lives here: prompts -> step, normalisation of the submitted value, the qa-tools
environment, the kept transcript and the provenance record."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.src.agents import planner
from backend.src.agents.generator import codegen
from backend.src.authoring.acp import prompts
from backend.src.authoring.types import (
    AgentInfo,
    AuthMode,
    BackendId,
    GenerateInput,
    HealInput,
    HealProposal,
    PlanInput,
    PlaywrightSpec,
    Provenance,
    StepResult,
    TestPlan,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
QA_TOOLS_NAMES = (
    "open_page", "snapshot_a11y", "verify_locator", "perform_action",
    "read_requirement", "submit_plan", "submit_spec", "submit_heal",
)
ALLOWED_TOOLS = frozenset(f"mcp__qa-tools__{n}" for n in QA_TOOLS_NAMES)
SUBMISSION = "submission.json"


def now() -> str:
    return datetime.now(UTC).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def detect_auth_mode(env: dict[str, str] | None = None) -> AuthMode:
    """Agents do not report their auth mode, so infer it from the environment the
    agent process will inherit."""
    env = dict(os.environ) if env is None else env
    truthy = ("1", "true", "yes")
    if env.get("CLAUDE_CODE_USE_BEDROCK", "").lower() in truthy:
        return "bedrock"
    if env.get("CLAUDE_CODE_USE_VERTEX", "").lower() in truthy:
        return "vertex"
    if env.get("ANTHROPIC_API_KEY"):
        return "api_key"
    return "local_user_cli"


def auth_hint(mode: AuthMode) -> str:
    if mode == "local_user_cli":
        return 'Claude Code session expired, run "claude" to log in again'
    return f"The agent rejected its credentials (auth mode: {mode}); check the API key / cloud provider configuration"


def agent_child_env(pass_api_key: bool) -> dict[str, str]:
    """The environment the agent process gets, built explicitly: the auth mode that
    provenance records is computed from THIS, not from our own process. Claude Code prefers
    ANTHROPIC_API_KEY over a local login and litellm loads .env into os.environ, so the key
    is withheld unless the operator opts in."""
    env = dict(os.environ)
    if not pass_api_key:
        env.pop("ANTHROPIC_API_KEY", None)
    return env


@dataclass
class Counters:
    tool_calls: int = 0
    denied: int = 0
    seen: set[str] = field(default_factory=set)
    limit: str | None = None  # which limit was hit
    turns: int = 0


@dataclass
class Outcome:
    value: dict[str, Any]
    provenance: Provenance
    usage: dict[str, Any] | None


def sum_usage(parts: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not parts:
        return None
    total: dict[str, Any] = {}
    for p in parts:
        for k, v in p.items():
            if isinstance(v, (int, float)):
                total[k] = total.get(k, 0) + v
    return total or None


class AgentStepBackend:
    """plan / generate on top of a subclass's `_run_step`."""

    id: BackendId

    # set by subclasses
    plan_timeout_s: float
    generate_timeout_s: float
    run_dir_base: str

    async def _run_step(
        self, step: str, prompt_text: str, template: str, *, tenant_id: str, timeout: float,
        registry: Any = None, environment_id: str | None = None, base_url: str | None = None,
        storage_state_path: str | None = None,
    ) -> Outcome:
        raise NotImplementedError

    async def plan(self, input: PlanInput) -> StepResult[TestPlan]:
        from backend.src.knowledge.retrieval import retrieve_for_planning

        context = input.context if input.context is not None else await retrieve_for_planning(
            input.session, query=input.feature_area, tenant_id=input.tenant_id, top_k=input.top_k,
            include_bugs=True, bug_severity_filter=["P0", "P1", "Sev1", "Sev2", "1", "2"],
        )
        out = await self._run_step(
            "plan", prompts.plan_prompt(input.feature_area, input.doc_version, context),
            prompts.plan_template(), tenant_id=input.tenant_id, timeout=self.plan_timeout_s,
        )
        # Same normalisation as the API path (ids, versions, joined source ids, manifest provenance).
        plan = planner._parse_plan(
            json.dumps(out.value), input.doc_version, source_text=planner._context_text(context)
        )
        return StepResult(plan, out.provenance, out.usage)

    async def generate(self, input: GenerateInput) -> StepResult[PlaywrightSpec]:
        out = await self._run_step(
            "generate", prompts.spec_prompt(input.test_card, input.registry), prompts.spec_template(),
            tenant_id=input.tenant_id, timeout=self.generate_timeout_s,
            registry=input.registry, environment_id=input.environment_id, base_url=input.base_url,
            storage_state_path=input.storage_state_path,
        )
        # The API path prepends the metadata header and scans the whole file; so do we.
        full = codegen._build_metadata_header(input.test_card) + "\n\n" + out.value["code"]
        violations = codegen.check_generated_code_safety(full)
        if violations:
            raise codegen.UnsafeGeneratedCodeError(
                f"Generated code for {input.test_card.get('test_id', 'unknown')} failed the "
                f"safety check and was not written: {'; '.join(violations)}"
            )
        return StepResult(full, out.provenance, out.usage)

    async def heal(self, input: HealInput) -> StepResult[HealProposal]:
        raise NotImplementedError(
            "Heal proposals are not implemented yet (healer._apply_fix is a stub); the Healer is v2."
        )

    # -- helpers for _run_step -------------------------------------------------
    def runs_base(self) -> Path:
        base = Path(self.run_dir_base) if self.run_dir_base else Path(tempfile.gettempdir()) / "tracewright-runs"
        base.mkdir(parents=True, exist_ok=True)
        return base

    def new_run_dir(self) -> tuple[str, Path]:
        run_id = uuid.uuid4().hex[:12]
        run_dir = self.runs_base() / run_id
        run_dir.mkdir()
        return run_id, run_dir

    @staticmethod
    def qa_env(
        step: str, run_dir: Path, tenant_id: str, *, registry: Any = None,
        environment_id: str | None = None, base_url: str | None = None, storage_state_path: str | None = None,
    ) -> dict[str, str]:
        env = {"QA_TOOLS_STEP": step, "QA_TOOLS_RUN_DIR": str(run_dir), "QA_TOOLS_TENANT_ID": tenant_id}
        if environment_id:
            env["QA_TOOLS_ENVIRONMENT_ID"] = environment_id
        if base_url:
            env["QA_TOOLS_BASE_URL"] = base_url
        if storage_state_path:
            env["QA_TOOLS_STORAGE_STATE_PATH"] = storage_state_path
        if registry is not None:
            reg_path = run_dir / "registry.json"
            reg_path.write_text(json.dumps(registry.to_dict()), encoding="utf-8")
            env["QA_TOOLS_REGISTRY_PATH"] = str(reg_path)
        return env

    def finish(
        self, run_id: str, run_dir: Path, transcript: Path, *, backend: BackendId, auth_mode: AuthMode,
        template: str, started: str, agent: AgentInfo, model: str | None, counters: Counters,
        usages: list[dict[str, Any]],
    ) -> Outcome:
        """Read the accepted submission, keep the transcript (lineage stores its hash),
        drop the scratch dir and build provenance."""
        doc = json.loads((run_dir / SUBMISSION).read_text(encoding="utf-8"))
        kept = self.runs_base() / "transcripts"
        kept.mkdir(exist_ok=True)
        kept_path = kept / f"{run_id}.jsonl"
        shutil.move(str(transcript), kept_path)
        shutil.rmtree(run_dir, ignore_errors=True)
        provenance = Provenance(
            backend=backend, auth_mode=auth_mode, prompt_template_hash=sha256_text(template),
            started_at=started, finished_at=now(), agent=agent, model_id=model,
            transcript_hash=hashlib.sha256(kept_path.read_bytes()).hexdigest(),
            transcript_path=str(kept_path), tool_call_count=counters.tool_calls,
            denied_tool_requests=counters.denied,
        )
        return Outcome(doc["value"], provenance, sum_usage(usages))


def qa_tools_command(python: str = "") -> tuple[str, list[str]]:
    """Command that starts the qa-tools server. Agent MCP entries have no cwd and the
    server must start in the repo root (package import, .env), so it changes directory itself."""
    import sys

    root = str(REPO_ROOT)
    code = (
        f"import os, sys; os.chdir({root!r}); sys.path.insert(0, {root!r}); "
        "import asyncio; from backend.src.qa_tools.server import main; asyncio.run(main())"
    )
    return python or sys.executable, ["-c", code]
