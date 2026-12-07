"""Per-run configuration, read from the environment the agent host sets when it
spawns the server. Nothing here is a tool argument: the agent cannot choose its
tenant, environment, origin or output location."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Step = Literal["plan", "generate", "heal"]
_STEPS = ("plan", "generate", "heal")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class QaToolsConfig:
    step: Step
    run_dir: Path
    tenant_id: str | None = None
    environment_id: str | None = None
    base_url: str | None = None
    registry_path: Path | None = None  # AppModelRegistry.to_dict() JSON (generate step)
    storage_state_path: Path | None = None  # EVAL ONLY: plaintext state of the demo app's public login
    max_retries: int = 2  # invalid submit_* retries after the first attempt (spec §4.2)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "QaToolsConfig":
        env = dict(os.environ) if env is None else env
        step = env.get("QA_TOOLS_STEP", "")
        if step not in _STEPS:
            raise ConfigError(f"QA_TOOLS_STEP must be one of {_STEPS}, got {step!r}")
        run_dir = env.get("QA_TOOLS_RUN_DIR", "")
        if not run_dir:
            raise ConfigError("QA_TOOLS_RUN_DIR is required")
        try:
            max_retries = int(env.get("QA_TOOLS_MAX_RETRIES", "2"))
        except ValueError as e:
            raise ConfigError("QA_TOOLS_MAX_RETRIES must be an integer") from e
        if max_retries < 0:
            raise ConfigError("QA_TOOLS_MAX_RETRIES must be >= 0")
        registry = env.get("QA_TOOLS_REGISTRY_PATH")
        return cls(
            step=step,  # type: ignore[arg-type]
            run_dir=Path(run_dir),
            tenant_id=env.get("QA_TOOLS_TENANT_ID") or None,
            environment_id=env.get("QA_TOOLS_ENVIRONMENT_ID") or None,
            base_url=env.get("QA_TOOLS_BASE_URL") or None,
            registry_path=Path(registry) if registry else None,
            storage_state_path=Path(env["QA_TOOLS_STORAGE_STATE_PATH"]) if env.get("QA_TOOLS_STORAGE_STATE_PATH") else None,
            max_retries=max_retries,
        )
