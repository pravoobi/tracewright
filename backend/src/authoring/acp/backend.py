"""AcpBackend: plan and generate through a coding agent over ACP.

Safety model (spec §4.2, SPIKES.md §3): the session is opened with the built-in tools
removed, account connectors excluded, and deny-by-default permissions; the agent's
only tools are qa-tools. A step passes only if qa-tools wrote a schema-valid
submission.json; free text is never parsed."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import structlog

from backend.src.agents import planner
from backend.src.agents.generator import codegen
from backend.src.authoring.acp import prompts, protocol
from backend.src.authoring.acp.errors import (
    AcpError,
    AcpProcessExited,
    AuthExpiredError,
    StepFailedError,
    StepLimitError,
)
from backend.src.authoring.acp.settings import PINNED_ADAPTER, AcpSettings
from backend.src.authoring.types import (
    AgentInfo,
    AuthMode,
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

log = structlog.get_logger()

REPO_ROOT = Path(__file__).resolve().parents[4]
QA_TOOLS_NAMES = (
    "open_page", "snapshot_a11y", "verify_locator", "perform_action",
    "read_requirement", "submit_plan", "submit_spec", "submit_heal",
)
ALLOWED_TOOLS = frozenset(f"mcp__qa-tools__{n}" for n in QA_TOOLS_NAMES)
_SUBMISSION = "submission.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def detect_auth_mode(env: dict[str, str] | None = None) -> AuthMode:
    """The adapter does not report its auth mode (authMethods is empty), so infer it
    from the environment the agent process will inherit."""
    env = dict(os.environ) if env is None else env
    truthy = ("1", "true", "yes")
    if env.get("CLAUDE_CODE_USE_BEDROCK", "").lower() in truthy:
        return "bedrock"
    if env.get("CLAUDE_CODE_USE_VERTEX", "").lower() in truthy:
        return "vertex"
    if env.get("ANTHROPIC_API_KEY"):
        return "api_key"
    return "local_user_cli"


def _auth_hint(mode: AuthMode) -> str:
    if mode == "local_user_cli":
        return 'Claude Code session expired, run "claude" to log in again'
    return f"The agent rejected its credentials (auth mode: {mode}); check the API key / cloud provider configuration"


@dataclass
class _Counters:
    tool_calls: int = 0
    denied: int = 0
    seen: set[str] = field(default_factory=set)
    limit: str | None = None  # which limit was hit
    turns: int = 0


@dataclass
class _Outcome:
    value: dict[str, Any]
    provenance: Provenance
    usage: dict[str, Any] | None


def _sum_usage(parts: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not parts:
        return None
    total: dict[str, Any] = {}
    for p in parts:
        for k, v in p.items():
            if isinstance(v, (int, float)):
                total[k] = total.get(k, 0) + v
    return total or None


class AcpBackend:
    id = "acp"

    def __init__(self, settings: AcpSettings | None = None, argv: list[str] | None = None) -> None:
        self._s = settings or AcpSettings()
        self._argv = argv  # tests inject a fake agent command
        self._active: set[protocol.AcpConnection] = set()

    # -- AuthoringBackend --------------------------------------------------
    async def describe(self) -> BackendInfo:
        name, version = self._pin() or ("", "")
        agent = AgentInfo(name=name or self._s.agent_command, version=version or "unknown")
        return BackendInfo(
            backend="acp", auth_mode=detect_auth_mode(self._child_env()), agent=agent,
            prompt_template_hashes={
                "plan": _hash(prompts.plan_template()), "generate": _hash(prompts.spec_template()),
            },
        )

    async def plan(self, input: PlanInput) -> StepResult[TestPlan]:
        from backend.src.knowledge.retrieval import retrieve_for_planning

        context = await retrieve_for_planning(
            input.session, query=input.feature_area, tenant_id=input.tenant_id, top_k=input.top_k,
            include_bugs=True, bug_severity_filter=["P0", "P1", "Sev1", "Sev2", "1", "2"],
        )
        out = await self._run_step(
            "plan", prompts.plan_prompt(input.feature_area, input.doc_version, context),
            prompts.plan_template(), tenant_id=input.tenant_id, timeout=self._s.plan_timeout_s,
        )
        # Same normalisation as the API path (ids, versions, joined source ids, manifest provenance).
        plan = planner._parse_plan(
            json.dumps(out.value), input.doc_version, source_text=planner._context_text(context)
        )
        return StepResult(plan, out.provenance, out.usage)

    async def generate(self, input: GenerateInput) -> StepResult[PlaywrightSpec]:
        out = await self._run_step(
            "generate", prompts.spec_prompt(input.test_card, input.registry), prompts.spec_template(),
            tenant_id=input.tenant_id, timeout=self._s.generate_timeout_s,
            registry=input.registry, environment_id=input.environment_id, base_url=input.base_url,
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

    async def dispose(self) -> None:
        await asyncio.gather(*(c.close() for c in list(self._active)), return_exceptions=True)

    # -- internals -----------------------------------------------------------
    def _pin(self) -> tuple[str, str] | None:
        """(name, version) from a pinned `pkg@version` argument, if there is one."""
        for a in self._s.agent_args:
            head, sep, version = a.rpartition("@")
            if sep and head:
                return head, version
        return None

    def _child_env(self) -> dict[str, str]:
        """The environment the agent process gets, built explicitly: auth mode and the
        provenance that records it are computed from THIS, not from our own process."""
        env = dict(os.environ)
        if not self._s.pass_api_key_to_agent:
            env.pop("ANTHROPIC_API_KEY", None)
        return env

    def _agent_argv(self) -> list[str]:
        return self._argv or protocol.resolve_command(self._s.agent_command, self._s.agent_args)

    def _runs_base(self) -> Path:
        base = Path(self._s.run_dir_base) if self._s.run_dir_base else Path(tempfile.gettempdir()) / "tracewright-runs"
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _qa_tools_entry(self, qa_env: dict[str, str]) -> dict[str, Any]:
        # The ACP mcpServers entry has no cwd, and the server must start in the repo
        # root (package import, .env), so the launcher changes directory itself.
        root = str(REPO_ROOT)
        code = (
            f"import os, sys; os.chdir({root!r}); sys.path.insert(0, {root!r}); "
            "import asyncio; from backend.src.qa_tools.server import main; asyncio.run(main())"
        )
        return protocol.mcp_server_entry("qa-tools", self._s.qa_tools_python or sys.executable, ["-c", code], qa_env)

    async def _run_step(
        self, step: str, prompt_text: str, template: str, *, tenant_id: str, timeout: float,
        registry: Any = None, environment_id: str | None = None, base_url: str | None = None,
    ) -> _Outcome:
        s = self._s
        run_id = uuid.uuid4().hex[:12]
        base = self._runs_base()
        run_dir = base / run_id
        run_dir.mkdir()
        transcript = run_dir / "transcript.jsonl"
        counters = _Counters()
        started = _now()
        child_env = self._child_env()
        auth_mode = detect_auth_mode(child_env)

        qa_env = {"QA_TOOLS_STEP": step, "QA_TOOLS_RUN_DIR": str(run_dir), "QA_TOOLS_TENANT_ID": tenant_id}
        if environment_id:
            qa_env["QA_TOOLS_ENVIRONMENT_ID"] = environment_id
        if base_url:
            qa_env["QA_TOOLS_BASE_URL"] = base_url
        if registry is not None:
            reg_path = run_dir / "registry.json"
            reg_path.write_text(json.dumps(registry.to_dict()), encoding="utf-8")
            qa_env["QA_TOOLS_REGISTRY_PATH"] = str(reg_path)

        conn: protocol.AcpConnection

        async def on_request(method: str, params: dict[str, Any]) -> Any:
            if method == "session/request_permission":
                name = protocol.requested_tool_name(params)
                allow = name in ALLOWED_TOOLS
                if not allow:
                    counters.denied += 1
                    log.warning("acp.permission_denied", tool=name, step=step)
                return protocol.permission_reply(params, allow)
            counters.denied += 1  # fs/*, terminal/*: not offered
            log.warning("acp.client_method_refused", method=method, step=step)
            raise protocol.MethodNotFound()

        def on_notification(method: str, params: dict[str, Any]) -> None:
            if method != "session/update":
                return
            update = params.get("update") or {}
            if update.get("sessionUpdate") != "tool_call":
                return
            tid = str(update.get("toolCallId"))
            if tid in counters.seen:
                return
            counters.seen.add(tid)
            counters.tool_calls += 1
            if counters.tool_calls > s.max_tool_calls and counters.limit is None:
                counters.limit = f"more than {s.max_tool_calls} tool calls"
                asyncio.get_running_loop().create_task(conn.close())

        conn = protocol.AcpConnection(
            self._agent_argv(), transcript_path=transcript, on_request=on_request,
            on_notification=on_notification, cwd=str(run_dir), env=child_env,
        )
        self._active.add(conn)
        agent_info: dict[str, Any] = {}
        model: str | None = None
        usages: list[dict[str, Any]] = []
        try:
            async with asyncio.timeout(timeout):
                await conn.start()
                init, session_id = await protocol.open_session(
                    conn, str(run_dir), [self._qa_tools_entry(qa_env)]
                )
                agent_info = init.get("agentInfo") or {}
                text = prompt_text
                while counters.turns < s.max_prompt_turns:
                    counters.turns += 1
                    result = await protocol.prompt(conn, session_id, text)
                    model = protocol.main_model(result) or model
                    if isinstance(result.get("usage"), dict):
                        usages.append(result["usage"])
                    if (run_dir / _SUBMISSION).exists():
                        break
                    text = prompts.follow_up(step)
                if not (run_dir / _SUBMISSION).exists():
                    raise StepFailedError(
                        f"the agent ended {counters.turns} prompt turn(s) without an accepted "
                        f"{prompts.SUBMIT_TOOL[step]} call; the step failed", str(run_dir),
                    )
        except AcpError:
            raise
        except TimeoutError:
            raise StepLimitError(f"{step} step timed out after {timeout:.0f}s", str(run_dir)) from None
        except Exception as e:
            if counters.limit:
                raise StepLimitError(f"{step} step stopped: {counters.limit}", str(run_dir)) from None
            if protocol.is_auth_error(e):
                raise AuthExpiredError(_auth_hint(auth_mode), str(run_dir)) from None
            if isinstance(e, AcpProcessExited):
                raise StepFailedError(f"the agent process ended before a result was submitted ({e})", str(run_dir)) from None
            raise
        finally:
            await conn.close()
            self._active.discard(conn)

        if counters.limit:  # the cap tripped but the prompt still returned
            raise StepLimitError(f"{step} step stopped: {counters.limit}", str(run_dir))
        doc = json.loads((run_dir / _SUBMISSION).read_text(encoding="utf-8"))
        # keep the transcript (lineage stores its hash); the rest of the run dir is scratch
        kept = base / "transcripts"
        kept.mkdir(exist_ok=True)
        kept_path = kept / f"{run_id}.jsonl"
        shutil.move(str(transcript), kept_path)
        shutil.rmtree(run_dir, ignore_errors=True)
        provenance = Provenance(
            backend="acp", auth_mode=auth_mode, prompt_template_hash=_hash(template),
            started_at=started, finished_at=_now(),
            agent=AgentInfo(name=str(agent_info.get("name", "unknown")), version=str(agent_info.get("version", "unknown"))),
            model_id=model, transcript_hash=hashlib.sha256(kept_path.read_bytes()).hexdigest(),
            transcript_path=str(kept_path), tool_call_count=counters.tool_calls,
            denied_tool_requests=counters.denied,
        )
        return _Outcome(doc["value"], provenance, _sum_usage(usages))
