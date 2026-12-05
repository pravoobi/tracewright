"""Step prompts for an agent backend. The system prompts are the API path's own
(planner_system.txt, _CODEGEN_SYSTEM); only the delivery rule differs: the result
goes through a submit_* tool, never free text. Imports a few private names from
agents/ on purpose, so both paths stay on one prompt."""
from __future__ import annotations

import json
from typing import Any

from backend.src.agents import planner
from backend.src.agents.generator import codegen

_PLAN_DELIVERY = """

HOW TO DELIVER (this overrides any instruction above about the response format):
You have no file or shell tools. Do NOT write the plan as text. Call the `submit_plan` tool
exactly once with {"test_cards": [...], "coverage_gaps": [...], "clarification_flags": [...]},
using the card fields described above. `read_requirement` returns the full text of a
requirement by logical_id if an excerpt is not enough. If `submit_plan` rejects the plan, the
error says what to fix: correct it and submit again."""

_SPEC_DELIVERY = """

HOW TO DELIVER (this overrides any instruction above about the response format):
You have no file or shell tools. Do NOT write the file as text. Call the `submit_spec` tool
with {"test_id": "<the card's test_id>", "code": "<the complete .ts file>"}. Do not include the
metadata comment header: it is added for you. The registry's locators are already verified; you
may use `verify_locator` / `snapshot_a11y` on the live app to check anything else you rely on.
If `submit_spec` rejects the file, the error says what to fix: correct it and submit again."""

SUBMIT_TOOL = {"plan": "submit_plan", "generate": "submit_spec", "heal": "submit_heal"}


def plan_template() -> str:
    return planner._SYSTEM_PROMPT + _PLAN_DELIVERY


def spec_template() -> str:
    return codegen._CODEGEN_SYSTEM + _SPEC_DELIVERY


def plan_prompt(feature_area: str, doc_version: str, context: dict[str, Any]) -> str:
    return plan_template() + "\n\n" + planner._build_prompt(feature_area, doc_version, context)


def spec_prompt(test_card: dict[str, Any], registry: Any) -> str:
    return (
        spec_template() + "\n\n"
        f"Test card:\n{json.dumps(test_card, indent=2)}\n\n"
        f"Page-object registry (verified locators only):\n{json.dumps(registry.to_dict(), indent=2)}\n\n"
        f"{codegen.import_menu(set(registry.pages), codegen.available_fixtures())}\n\n"
        "Generate the test file."
    )


def follow_up(step: str) -> str:
    tool = SUBMIT_TOOL[step]
    return (
        f"You have not delivered a result: no `{tool}` call has been accepted. Do not reply with text. "
        f"Call `{tool}` now with the finished result."
    )
