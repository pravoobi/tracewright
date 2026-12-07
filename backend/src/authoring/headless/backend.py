"""HeadlessClaudeBackend: plan and generate through `claude -p` (spec §4.3).

The fallback for machines where the ACP adapter cannot be installed. Same qa-tools, same
schema, same rule: a step passes only if qa-tools wrote a schema-valid submission.json.

Restriction (flags confirmed in spikes/acp/SPIKES.md §4): `--tools ""` removes the built-in
tools, `--strict-mcp-config` + a config holding only qa-tools keeps account connectors out,
`--allowedTools mcp__qa-tools__*` + `--permission-mode dontAsk` deny everything else without
asking. The init event is checked too: if anything beyond qa-tools shows up, the run is killed.

One prompt turn per step. ACP re-prompts when the agent never submits; here that would need
`--resume`, i.e. session persistence inside ~/.claude, which we do not touch. qa-tools' own
retry budget already covers invalid submissions inside the single turn.

No `--max-turns` exists in 2.1.336, so the tool-call and assistant-turn limits are counted
from the stream, next to a wall-clock timeout and the CLI's --max-budget-usd."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import structlog
from backend.src.authoring.acp import prompts
from backend.src.authoring.acp.errors import (
    AcpError,
    AuthExpiredError,
    StepFailedError,
    StepLimitError,
)
from backend.src.authoring.agent_common import (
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
from backend.src.authoring.headless import stream
from backend.src.authoring.headless.settings import HeadlessSettings
from backend.src.authoring.types import AgentInfo, BackendInfo

log = structlog.get_logger()

AGENT_NAME = "claude-code"


def _resolve(command: str) -> list[str]:
    import shutil

    return [shutil.which(command) or command]


class HeadlessClaudeBackend(AgentStepBackend):
    id = "headless-claude"

    def __init__(self, settings: HeadlessSettings | None = None, argv: list[str] | None = None) -> None:
        self._s = settings or HeadlessSettings()
        self._argv = argv  # tests inject a fake `claude`
        self._active: set[asyncio.subprocess.Process] = set()
        self._version: str | None = None
        self.plan_timeout_s = self._s.plan_timeout_s
        self.generate_timeout_s = self._s.generate_timeout_s
        self.run_dir_base = self._s.run_dir_base

    # -- AuthoringBackend --------------------------------------------------
    async def describe(self) -> BackendInfo:
        return BackendInfo(
            backend="headless-claude", auth_mode=detect_auth_mode(self.child_env()),
            agent=AgentInfo(name=AGENT_NAME, version=await self.cli_version()),
            prompt_template_hashes={
                "plan": sha256_text(prompts.plan_template()), "generate": sha256_text(prompts.spec_template()),
            },
        )

    async def dispose(self) -> None:
        for p in list(self._active):
            await _stop(p)

    # -- internals -----------------------------------------------------------
    def child_env(self) -> dict[str, str]:
        return agent_child_env(self._s.pass_api_key_to_agent)

    def cli_argv(self) -> list[str]:
        return self._argv or _resolve(self._s.command)

    async def cli_version(self) -> str:
        """`claude --version`, cached ("2.1.337 (Claude Code)" -> "2.1.337"; "unknown" if unreadable)."""
        if self._version is None:
            version = "unknown"
            try:
                proc = await asyncio.create_subprocess_exec(
                    *self.cli_argv(), "--version", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, env=self.child_env(),
                )
                out, _ = await asyncio.wait_for(proc.communicate(), 30)
                parsed = stream.parse_version(out.decode("utf-8", "replace"))
                if parsed:
                    version = ".".join(map(str, parsed))
            except (TimeoutError, OSError):
                pass
            self._version = version
        return self._version

    async def _require_version(self) -> str:
        version = await self.cli_version()
        have, need = stream.parse_version(version), stream.parse_version(self._s.min_cli_version)
        if have is None:
            raise StepFailedError(
                f"could not run `{self._s.command} --version`: is Claude Code installed and on PATH?"
            )
        if need and have < need:
            raise StepFailedError(
                f"Claude Code {version} is older than the required {self._s.min_cli_version}; update it (claude update)"
            )
        return version

    def build_command(self, mcp_config: Path) -> list[str]:
        cmd = [
            *self.cli_argv(), "-p", "--output-format", "stream-json", "--verbose",
            "--strict-mcp-config", "--mcp-config", str(mcp_config),
            "--tools", "", "--allowedTools", "mcp__qa-tools__*",
            "--permission-mode", "dontAsk",
            "--max-budget-usd", f"{self._s.max_budget_usd:g}",
            "--no-session-persistence",
        ]
        if self._s.model:
            cmd += ["--model", self._s.model]
        return cmd

    def mcp_config(self, qa_env: dict[str, str]) -> dict[str, Any]:
        command, args = qa_tools_command(self._s.qa_tools_python)
        return {"mcpServers": {"qa-tools": {"command": command, "args": args, "env": qa_env}}}

    async def _run_step(
        self, step: str, prompt_text: str, template: str, *, tenant_id: str, timeout: float,
        registry: Any = None, environment_id: str | None = None, base_url: str | None = None,
        storage_state_path: str | None = None,
    ) -> Outcome:
        s = self._s
        version = await self._require_version()
        run_id, run_dir = self.new_run_dir()
        transcript = run_dir / "transcript.jsonl"
        counters = Counters()
        started = now()
        child_env = self.child_env()
        auth_mode = detect_auth_mode(child_env)
        qa_env = self.qa_env(step, run_dir, tenant_id, registry=registry, environment_id=environment_id, base_url=base_url,
                          storage_state_path=storage_state_path)
        config_path = run_dir / "mcp.json"
        config_path.write_text(json.dumps(self.mcp_config(qa_env)), encoding="utf-8")
        cmd = self.build_command(config_path)
        state = stream.StreamState(counters, s.max_tool_calls, s.max_assistant_turns)
        tail: list[str] = []

        def log_line(direction: str, msg: Any) -> None:
            tf.write(json.dumps({"t": int(time.time() * 1000), "dir": direction, "m": msg}) + "\n")
            tf.flush()

        proc: asyncio.subprocess.Process | None = None
        with open(transcript, "w", encoding="utf-8") as tf:
            log_line("out", {"argv": cmd[len(self.cli_argv()):], "prompt": prompt_text})
            try:
                async with asyncio.timeout(timeout):
                    proc = await asyncio.create_subprocess_exec(
                        *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE, env=child_env, cwd=str(run_dir), limit=32 * 1024 * 1024,
                    )
                    self._active.add(proc)
                    drain = asyncio.create_task(_drain(proc.stderr, tail))
                    # the prompt goes over stdin: a plan prompt carries retrieved context and
                    # Windows limits a command line to ~32k characters
                    assert proc.stdin and proc.stdout
                    proc.stdin.write(prompt_text.encode("utf-8"))
                    await proc.stdin.drain()
                    proc.stdin.close()
                    while line := await proc.stdout.readline():
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        log_line("in", event)
                        state.feed(event)
                        if state.init_problem or counters.limit or state.auth_failed:
                            await _stop(proc)  # restriction not in effect, a limit, or not logged in
                            break
                    await proc.wait()
                    await asyncio.gather(drain, return_exceptions=True)
            except TimeoutError:
                raise StepLimitError(f"{step} step timed out after {timeout:.0f}s", str(run_dir)) from None
            except AcpError:
                raise
            except OSError as e:
                raise StepFailedError(f"could not start `{s.command}`: {e}", str(run_dir)) from None
            finally:
                if proc is not None:
                    await _stop(proc)
                    self._active.discard(proc)

        self._raise_for_outcome(step, state, counters, run_dir, auth_mode, tail)
        result = state.result or {}
        usage = stream.usage_from_result(result)
        return self.finish(
            run_id, run_dir, transcript, backend="headless-claude", auth_mode=auth_mode, template=template,
            started=started, agent=AgentInfo(name=AGENT_NAME, version=version),
            model=stream.main_model(result, state.model), counters=counters, usages=[usage] if usage else [],
        )

    def _raise_for_outcome(
        self, step: str, state: stream.StreamState, counters: Counters, run_dir: Path, auth_mode: Any, tail: list[str],
    ) -> None:
        d = str(run_dir)
        if state.init_problem:
            raise StepFailedError(f"the agent session is not restricted to qa-tools ({state.init_problem}); the step was stopped", d)
        if state.auth_failed:
            raise AuthExpiredError(auth_hint(auth_mode), d)
        if counters.limit:
            raise StepLimitError(f"{step} step stopped: {counters.limit}", d)
        result = state.result
        if result is None:
            detail = " | ".join(tail[-3:])
            raise StepFailedError(f"the agent process ended before a result was submitted ({detail or 'no output'})", d)
        if result.get("is_error"):
            subtype = str(result.get("subtype") or "")
            if "budget" in subtype:
                raise StepLimitError(f"{step} step stopped: the --max-budget-usd cap of {self._s.max_budget_usd:g} was reached", d)
            raise StepFailedError(f"the agent run failed: {str(result.get('result') or subtype)[:200]}", d)
        if not (run_dir / SUBMISSION).exists():
            raise StepFailedError(
                f"the agent finished without an accepted {prompts.SUBMIT_TOOL[step]} call; the step failed", d
            )


async def _drain(reader: asyncio.StreamReader | None, tail: list[str]) -> None:
    if reader is None:
        return
    while line := await reader.readline():
        tail.append(line.decode("utf-8", "replace").rstrip()[:300])
        del tail[:-40]


async def _stop(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), 5)
    except TimeoutError:
        proc.kill()
        await proc.wait()
