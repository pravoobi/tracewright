"""qa-tools handlers: plain async methods, independent of the MCP transport.

Rules enforced here (spec §4.2):
  * only a schema-valid `submit_*` for THIS run's step is ever written, atomically,
    to <run_dir>/submission.json; no file means the step did not pass;
  * an invalid submission is returned to the agent as an error; after
    `max_retries` retries the server locks and refuses further submissions;
  * every call is appended to <run_dir>/calls.jsonl (feeds the transcript hash and
    tool-call count in provenance).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from pydantic import ValidationError

from backend.src.qa_tools.browser import BrowserNotConfigured, BrowserSession
from backend.src.qa_tools.config import QaToolsConfig
from backend.src.qa_tools.schemas import SUBMIT_SCHEMAS, format_errors

SUBMIT_TOOL_FOR_STEP = {"plan": "submit_plan", "generate": "submit_spec", "heal": "submit_heal"}
_MAX_SNAPSHOT_CHARS = 20_000

RequirementFetcher = Callable[[str, str], Awaitable[dict[str, Any] | None]]


class ToolRejected(Exception):
    """The call failed; the message is returned to the agent as an error result."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _db_fetch_requirement(tenant_id: str, logical_id: str) -> dict[str, Any] | None:
    import uuid

    from sqlalchemy import select

    from backend.src.db.models import Chunk
    from backend.src.db.session import async_session_factory

    async with async_session_factory() as session:
        row = (
            await session.execute(
                select(Chunk)
                .where(
                    Chunk.tenant_id == uuid.UUID(tenant_id),
                    Chunk.logical_id == logical_id,
                    # the same gate the planner's retrieval applies
                    Chunk.review_status.in_(["auto_approved", "approved"]),
                )
                .order_by(Chunk.page_number)
                .limit(1)
            )
        ).scalar_one_or_none()
    if row is None:
        return None
    return {
        "logical_id": row.logical_id,
        "display_ref": row.display_ref,
        "section_path": row.section_path,
        "chunk_type": row.chunk_type,
        "content": row.content,
    }


class QaTools:
    def __init__(
        self,
        config: QaToolsConfig,
        browser: BrowserSession | None = None,
        fetch_requirement: RequirementFetcher | None = None,
    ) -> None:
        self.config = config
        self.browser = browser or BrowserSession(
            config.base_url, config.tenant_id, config.environment_id,
            storage_state_path=config.storage_state_path,
        )
        self._fetch_requirement = fetch_requirement or _db_fetch_requirement
        self.invalid_submissions = 0
        self.accepted = False
        config.run_dir.mkdir(parents=True, exist_ok=True)

    # -- bookkeeping -------------------------------------------------------
    @property
    def locked(self) -> bool:
        return self.invalid_submissions > self.config.max_retries

    @property
    def submission_path(self):
        return self.config.run_dir / "submission.json"

    def _log_call(self, tool: str, args: dict[str, Any], ok: bool, note: str = "") -> None:
        entry = {"ts": _now(), "tool": tool, "ok": ok,
                 "args": json.dumps(args, default=str)[:300], "note": note[:300]}
        with open(self.config.run_dir / "calls.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Dispatch one tool call; logs it either way."""
        handler = getattr(self, name, None)
        if name not in TOOL_NAMES or handler is None:
            self._log_call(name, args, False, "unknown tool")
            raise ToolRejected(f"unknown tool {name!r}")
        try:
            result = await handler(**args)
        except ToolRejected as e:
            self._log_call(name, args, False, str(e))
            raise
        except TypeError as e:  # wrong/missing argument names
            self._log_call(name, args, False, str(e))
            raise ToolRejected(f"bad arguments for {name}: {e}") from e
        except BrowserNotConfigured as e:
            self._log_call(name, args, False, str(e))
            raise ToolRejected(str(e)) from e
        self._log_call(name, args, True)
        return result

    # -- live-app tools ----------------------------------------------------
    async def open_page(self, url: str) -> dict[str, Any]:
        if not isinstance(url, str) or not self.browser.url_ok(url):
            raise ToolRejected("url is outside the environment's origin; only same-origin pages can be opened")
        page = await self.browser.page()
        try:
            await page.goto(url, wait_until="networkidle")
        except Exception as e:
            raise ToolRejected(f"navigation failed: {str(e)[:200]}") from e
        return {"url": page.url, "title": await page.title()}

    async def snapshot_a11y(self) -> dict[str, Any]:
        from backend.src.agents.generator.flows import _snapshot_with_testids

        page = await self.browser.page()
        snap = await _snapshot_with_testids(page)
        return {"url": page.url, "snapshot": snap[:_MAX_SNAPSHOT_CHARS]}

    async def verify_locator(
        self,
        description: str,
        role: str | None = None,
        name: str | None = None,
        testid: str | None = None,
        css: str | None = None,
    ) -> dict[str, Any]:
        from backend.src.agents.generator.locators import find_verified_locator

        if not (role or testid or css):
            raise ToolRejected("give at least one of role, testid or css")
        page = await self.browser.page()
        res = await find_verified_locator(
            page, description, role_hint=role, name_hint=name, testid_hint=testid, css_hint=css
        )
        return asdict(res)

    async def perform_action(
        self,
        action: str,
        role: str | None = None,
        name: str | None = None,
        testid: str | None = None,
        value: str | None = None,
    ) -> dict[str, Any]:
        from backend.src.agents.generator.state_probe import replay_steps, validate_steps

        step: dict[str, Any] = {"action": action, "role": role, "name": name, "testid": testid}
        if value is not None:
            step["value"] = value
        # Same vetting as the Phase 1 probes: fill/click only, one exact element,
        # destructive-looking targets refused, fill values limited to inert text
        # (allowed_text="" => nothing is "quoted from the cards").
        steps = validate_steps([step], allowed_text="", url_ok=None)
        if steps is not None and validate_steps([_word_split(step)], allowed_text="", url_ok=None) is None:
            steps = None  # a hyphenated/camelCase target (sign-out, placeOrder) the deny-list missed
        if steps is None:
            raise ToolRejected(
                "action refused: only fill/click on a role+name or testid target, fill values "
                "of plain text, and no destructive targets (pay, delete, sign out, ...)"
            )
        page = await self.browser.page()
        ok = await replay_steps(page, steps)
        if not ok:
            raise ToolRejected("action failed: the target did not resolve to exactly one element or the step errored")
        return {"ok": True, "url": page.url}

    async def read_requirement(self, logical_id: str) -> dict[str, Any]:
        if not self.config.tenant_id:
            raise ToolRejected("no tenant configured for this run")
        if not isinstance(logical_id, str) or not logical_id.startswith("REQ-"):
            raise ToolRejected("logical_id must look like REQ-xxxxxx")
        found = await self._fetch_requirement(self.config.tenant_id, logical_id)
        if found is None:
            raise ToolRejected(f"no approved requirement {logical_id} for this tenant")
        return found

    # -- submit tools ------------------------------------------------------
    async def submit_plan(self, **payload: Any) -> dict[str, Any]:
        return await self._submit("plan", payload)

    async def submit_spec(self, **payload: Any) -> dict[str, Any]:
        return await self._submit("generate", payload)

    async def submit_heal(self, **payload: Any) -> dict[str, Any]:
        return await self._submit("heal", payload)

    async def _submit(self, step: str, payload: dict[str, Any]) -> dict[str, Any]:
        tool = SUBMIT_TOOL_FOR_STEP[step]
        if step != self.config.step:
            raise ToolRejected(f"{tool} is not available in a '{self.config.step}' step; use {SUBMIT_TOOL_FOR_STEP[self.config.step]}")
        if self.accepted:
            raise ToolRejected("a submission was already accepted for this step")
        if self.locked:
            raise ToolRejected("too many invalid submissions: this step has failed and no more submissions are accepted")
        try:
            model = SUBMIT_SCHEMAS[step].model_validate(payload)
            value = model.model_dump(mode="json", exclude_none=True)
            if step == "generate":
                value["code"] = await self._check_spec(value)
        except ValidationError as e:
            self._invalid(format_errors(e))
        except _GateFailure as e:
            self._invalid(e.problems)
        self._write_submission(tool, step, value)
        self.accepted = True
        return {"accepted": True}

    def _invalid(self, errors: list[str]) -> None:
        self.invalid_submissions += 1
        left = max(self.config.max_retries - (self.invalid_submissions - 1), 0)
        tail = (f"You have {left} retr{'y' if left == 1 else 'ies'} left; fix these and submit again."
                if left else "No retries left: the step has failed.")
        raise ToolRejected("submission rejected:\n- " + "\n- ".join(errors) + "\n" + tail)

    async def _check_spec(self, value: dict[str, Any]) -> str:
        """The same gates the API path applies before a spec is accepted."""
        from backend.src.agents.generator import codegen

        code = codegen.strip_code_fences(value["code"])
        problems: list[str] = []
        problems += [f"unsafe code: {v}" for v in codegen.check_generated_code_safety(code)]
        registry = self._load_registry()
        if registry is not None:
            names = set(registry.pages)
            problems += [f"import points at nothing: {s}"
                         for s in codegen.unresolved_imports(code, names, codegen.available_fixtures())]
            problems += [f"not in the verified page-object registry: {m}"
                         for m in codegen.unresolved_page_object_members(code, registry)]
        if not problems:  # tsc is slow; only when the cheap gates pass
            problems += [f"TypeScript: {e}" for e in await asyncio.to_thread(codegen.typecheck_generated, code)]
        if problems:
            raise _GateFailure(problems[:12])
        return code

    def _load_registry(self):
        from backend.src.agents.generator.app_model import AppModelRegistry

        path = self.config.registry_path
        if path is None:
            return None
        try:
            return AppModelRegistry.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError) as e:
            raise ToolRejected(f"server misconfigured: cannot read the page-object registry ({type(e).__name__})") from e

    def _write_submission(self, tool: str, step: str, value: dict[str, Any]) -> None:
        doc = {"tool": tool, "step": step, "accepted_at": _now(), "value": value}
        tmp = self.submission_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        os.replace(tmp, self.submission_path)  # never a half-written submission

    async def close(self) -> None:
        await self.browser.close()


def _word_split(step: dict[str, Any]) -> dict[str, Any]:
    """The deny-list in state_probe matches words ("sign out", "place order"), but test ids are
    usually sign-out / sign_out / signOut. Re-vet a copy with the separators turned into spaces."""
    def split(s: Any) -> Any:
        if not isinstance(s, str):
            return s
        return re.sub(r"[-_]+", " ", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", s))

    return {**step, "name": split(step.get("name")), "testid": split(step.get("testid"))}


class _GateFailure(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


TOOL_NAMES = (
    "open_page", "snapshot_a11y", "verify_locator", "perform_action",
    "read_requirement", "submit_plan", "submit_spec", "submit_heal",
)
