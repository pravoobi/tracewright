"""HeadlessClaudeBackend settings, env prefix AUTHORING_HEADLESS_ (kept out of config.py,
which is on the evals path filter)."""
from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Phase 0 confirmed the flag set on 2.1.336 (spikes/acp/SPIKES.md §4).
MIN_CLI_VERSION = "2.1.336"


class HeadlessSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AUTHORING_HEADLESS_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    command: str = "claude"
    min_cli_version: str = MIN_CLI_VERSION
    # empty = the CLI's own default model
    model: str = ""
    # same rule as the ACP backend: Claude Code prefers ANTHROPIC_API_KEY over a local login,
    # so the key is withheld unless the operator opts in (server mode / CI needs it).
    pass_api_key_to_agent: bool = False
    qa_tools_python: str = ""

    plan_timeout_s: float = 600.0
    generate_timeout_s: float = 300.0
    # `claude -p` has no --max-turns (2.1.336): these are enforced from the event stream.
    max_tool_calls: int = Field(default=60, ge=1)
    max_assistant_turns: int = Field(default=40, ge=1)
    # --max-budget-usd, the CLI's own spend cap per step
    max_budget_usd: float = Field(default=2.0, gt=0)

    run_dir_base: str = ""
