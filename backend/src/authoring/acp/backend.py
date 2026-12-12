"""AcpBackend: plan and generate through a coding agent over ACP.

Safety model (spec §4.2, SPIKES.md §3): the session is opened with the built-in tools
removed, account connectors excluded, and deny-by-default permissions; the agent's
only tools are qa-tools. A step passes only if qa-tools wrote a schema-valid
submission.json; free text is never parsed."""
from __future__ import annotations

import asyncio
from typing import Any

import structlog
from backend.src.authoring.acp import prompts, protocol
from backend.src.authoring.acp.errors import (
    AcpError,
    AcpProcessExited,
    AuthExpiredError,
    StepFailedError,
    StepLimitError,
)
from backend.src.authoring.acp.settings import AcpSettings
from backend.src.authoring.agent_common import (  # noqa: F401  (re-exported: tests and doctor import these from here)
    ALLOWED_TOOLS,
    QA_TOOLS_NAMES,
    REPO_ROOT,
    SUBMISSION,
    AgentStepBackend,
    Counters,
    Outcome,
    agent_child_env,
    auth_hint,
    detect_auth_mode,
    now,
    qa_tools_command,
    sha256_text,
)
from backend.src.authoring.types import AgentInfo, BackendInfo

log = structlog.get_logger()


class AcpBackend(AgentStepBackend):
    id = "acp"

    def __init__(self, settings: AcpSettings | None = None, argv: list[str] | None = None) -> None:
        self._s = settings or AcpSettings()
        self._argv = argv  # tests inject a fake agent command
        self._active: set[protocol.AcpConnection] = set()
        self.plan_timeout_s = self._s.plan_timeout_s
        self.generate_timeout_s = self._s.generate_timeout_s
        self.run_dir_base = self._s.run_dir_base

    # -- AuthoringBackend --------------------------------------------------
    async def describe(self) -> BackendInfo:
        name, version = self.pin() or ("", "")
        agent = AgentInfo(name=name or self._s.agent_command, version=version or "unknown")
        return BackendInfo(
            backend="acp", auth_mode=detect_auth_mode(self.child_env()), agent=agent,
            prompt_template_hashes={
                "plan": sha256_text(prompts.plan_template()), "generate": sha256_text(prompts.spec_template()),
            },
        )

    async def dispose(self) -> None:
        await asyncio.gather(*(c.close() for c in list(self._active)), return_exceptions=True)

    # -- internals -----------------------------------------------------------
    def pin(self) -> tuple[str, str] | None:
        """(name, version) from a pinned `pkg@version` argument, if there is one."""
        for a in self._s.agent_args:
            head, sep, version = a.rpartition("@")
            if sep and head:
                return head, version
        return None

    def child_env(self) -> dict[str, str]:
        return agent_child_env(self._s.pass_api_key_to_agent)

    def agent_argv(self) -> list[str]:
        return self._argv or protocol.resolve_command(self._s.agent_command, self._s.agent_args)

    def qa_tools_entry(self, qa_env: dict[str, str]) -> dict[str, Any]:
        command, args = qa_tools_command(self._s.qa_tools_python)
        return protocol.mcp_server_entry("qa-tools", command, args, qa_env)

    async def _run_step(
        self, step: str, prompt_text: str, template: str, *, tenant_id: str, timeout: float,
        registry: Any = None, environment_id: str | None = None, base_url: str | None = None,
        storage_state_path: str | None = None,
    ) -> Outcome:
        s = self._s
        run_id, run_dir = self.new_run_dir()
        transcript = run_dir / "transcript.jsonl"
        counters = Counters()
        started = now()
        child_env = self.child_env()
        auth_mode = detect_auth_mode(child_env)
        qa_env = self.qa_env(step, run_dir, tenant_id, registry=registry, environment_id=environment_id, base_url=base_url,
                          storage_state_path=storage_state_path)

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
            self.agent_argv(), transcript_path=transcript, on_request=on_request,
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
                    conn, str(run_dir), [self.qa_tools_entry(qa_env)]
                )
                agent_info = init.get("agentInfo") or {}
                text = prompt_text
                while counters.turns < s.max_prompt_turns:
                    counters.turns += 1
                    result = await protocol.prompt(conn, session_id, text)
                    model = protocol.main_model(result) or model
                    if isinstance(result.get("usage"), dict):
                        usages.append(result["usage"])
                    if (run_dir / SUBMISSION).exists():
                        break
                    text = prompts.follow_up(step)
                if not (run_dir / SUBMISSION).exists():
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
                raise AuthExpiredError(auth_hint(auth_mode), str(run_dir)) from None
            if isinstance(e, AcpProcessExited):
                raise StepFailedError(f"the agent process ended before a result was submitted ({e})", str(run_dir)) from None
            raise
        finally:
            await conn.close()
            self._active.discard(conn)

        if counters.limit:  # the cap tripped but the prompt still returned
            raise StepLimitError(f"{step} step stopped: {counters.limit}", str(run_dir))
        return self.finish(
            run_id, run_dir, transcript, backend="acp", auth_mode=auth_mode, template=template, started=started,
            agent=AgentInfo(name=str(agent_info.get("name", "unknown")), version=str(agent_info.get("version", "unknown"))),
            model=model, counters=counters, usages=usages,
        )
