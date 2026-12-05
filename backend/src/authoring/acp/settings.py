"""ACP backend settings, env prefix AUTHORING_ACP_.

Kept apart from config.py on purpose: config.py is on the evals path filter, and
these settings have no effect on the API path. Per-feature routing
(authoring_*_backend) stays in config.py."""
from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Pinned: the `_meta.claudeCode.options` pass-through is adapter-specific (SPIKES.md §7).
PINNED_ADAPTER = "@agentclientprotocol/claude-agent-acp@0.114.0"


class AcpSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AUTHORING_ACP_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    agent_command: str = "npx"
    agent_args: list[str] = Field(default_factory=lambda: ["--yes", PINNED_ADAPTER])
    # Claude Code prefers ANTHROPIC_API_KEY over a local login. litellm loads .env into
    # os.environ, so without this the agent would silently bill the API key even when
    # the operator means to use their own Claude Code plan. Off = the key is removed
    # from the agent's environment (local login / cloud provider flags still pass).
    pass_api_key_to_agent: bool = False
    # python used to launch the qa-tools server; empty = this interpreter
    qa_tools_python: str = ""

    plan_timeout_s: float = 600.0
    generate_timeout_s: float = 300.0
    max_tool_calls: int = Field(default=60, ge=1)
    max_prompt_turns: int = Field(default=3, ge=1)

    # base for per-step run dirs; empty = <tempdir>/tracewright-runs
    run_dir_base: str = ""
