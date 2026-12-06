"""run_tests: a deterministic Playwright run (no LLM) summarised to a few KB."""
from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any

from backend.src.api.tests import _STATUS_MAP, _clean_error, _extract_test_id, _walk_specs
from backend.src.dev_mcp.config import DevMcpConfig

TEST_ID = re.compile(r"^TC-[A-Za-z0-9_-]{1,80}$")
MAX_FAILURES = 20
MAX_ERROR_CHARS = 300
_SECRETISH = ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL")


class RunRejected(Exception):
    pass


def child_env(config: DevMcpConfig, base_url: str | None) -> dict[str, str]:
    """The test process needs no model credentials, so anything secret-looking is dropped."""
    env = {k: v for k, v in os.environ.items() if not any(s in k.upper() for s in _SECRETISH)}
    if base_url or config.base_url:
        env["BASE_URL"] = base_url or config.base_url or ""
    if config.storage_state_path:
        env["STORAGE_STATE_PATH"] = config.storage_state_path
    return env


def build_argv(config: DevMcpConfig, test_id: str | None) -> list[str]:
    argv = [*config.playwright_cmd, "test", "--reporter=json"]
    if test_id is not None:
        if not isinstance(test_id, str) or not TEST_ID.match(test_id):
            raise RunRejected("test_id must look like TC-XXX-001")
        argv += ["--grep", rf"{test_id}(?![\w-])"]  # TC-1 must not match TC-10
    return argv


def summarize(report: dict[str, Any], test_id: str | None = None) -> dict[str, Any]:
    counts = {"passed": 0, "failed": 0, "skipped": 0}
    failures: list[dict[str, Any]] = []
    duration = 0
    for spec, titles in _walk_specs(report.get("suites", [])):
        tid = _extract_test_id([*titles, spec.get("title", "")])
        if test_id is not None and tid != test_id:
            continue
        for test in spec.get("tests", []):
            results = test.get("results") or []
            last = results[-1] if results else {}
            status = _STATUS_MAP.get(last.get("status", "skipped"), "failed")
            counts[status] += 1
            duration += sum(r.get("duration", 0) for r in results)
            if status == "failed" and len(failures) < MAX_FAILURES:
                errors = last.get("errors") or []
                message = _clean_error(errors[0].get("message")) if errors else None
                failures.append({"test_id": tid, "title": spec.get("title", ""), "file": spec.get("file"),
                                 "error": (message or "")[:MAX_ERROR_CHARS]})
    return {"total": sum(counts.values()), **counts, "duration_ms": duration, "failures": failures,
            "failures_truncated": counts["failed"] > len(failures), "artifacts_dir": "test-scaffold/test-results/"}


async def run_tests(config: DevMcpConfig, test_id: str | None = None, base_url: str | None = None) -> dict[str, Any]:
    argv = build_argv(config, test_id)
    if not config.scaffold_dir.is_dir():
        raise RunRejected(f"the test scaffold was not found at {config.scaffold_dir}")
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=str(config.scaffold_dir), env=child_env(config, base_url), limit=64 * 1024 * 1024,
        )
    except OSError as e:
        raise RunRejected(f"could not start Playwright: {e}") from None
    try:
        out, err = await asyncio.wait_for(proc.communicate(), config.run_timeout_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RunRejected(f"the test run timed out after {config.run_timeout_s:.0f}s") from None
    try:
        report = json.loads(out.decode("utf-8", "replace"))
        if not isinstance(report, dict):
            raise ValueError
    except ValueError:
        tail = _clean_error(err.decode("utf-8", "replace").strip()[-MAX_ERROR_CHARS:]) or "no output"
        raise RunRejected(f"Playwright produced no JSON report (exit {proc.returncode}): {tail}") from None
    return summarize(report, test_id)
