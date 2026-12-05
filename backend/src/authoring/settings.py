"""Authoring settings (env prefix AUTHORING_). Separate from config.py, which is on the
evals path filter; nothing here affects the API path's prompts or model calls."""
from __future__ import annotations

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class AuthoringSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AUTHORING_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Which backends reuse earlier output for unchanged inputs (spec §4.4):
    #   agent = acp / headless-claude only (default; the API path stays "plan every time")
    #   all   = every backend, off = never.
    cache: Literal["agent", "all", "off"] = "agent"

    # Who runs the agent (spec §3). `local` = a developer's own machine and their own
    # logged-in CLI. `server` = a team-serving server or CI job: only an API key,
    # Bedrock or Vertex is allowed, never one person's subscription. `qa doctor`
    # fails `server` + local_user_cli.
    deployment: Literal["local", "server"] = "local"


authoring_settings = AuthoringSettings()


def cache_enabled(backend_id: str) -> bool:
    mode = authoring_settings.cache
    return mode == "all" or (mode == "agent" and backend_id != "api")
