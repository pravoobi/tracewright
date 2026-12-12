"""Authoring-backend eval: plan and generate through api vs acp vs headless-claude.

    QA_REAL_AGENT=1 uv run python -m backend.evals.run_backend_eval --smoke
    QA_REAL_AGENT=1 uv run python -m backend.evals.run_backend_eval --budget-usd 10

Same golden inputs through the AuthoringBackend interface (not the API-path functions the
planner/codegen evals call), scored with those evals' own metric code. Needs: the dev
database (the api path records its LLM calls), the demo app running (default
http://localhost:4000), Playwright in test-scaffold, ANTHROPIC_API_KEY for `api`, and a
logged-in Claude Code for the agent backends. REAL MODEL CALLS: local and opt-in only; CI never
runs this (spec section 6). The agent backends run on your Claude Code login: the key is
withheld from them.

--smoke runs one plan case and two cards per backend and writes only results/ (no doc).
A full run writes docs/evals/coding-agent-backend.md.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from backend.evals import backend_eval_lib as lib
from backend.evals.planner_cases import build_cases
from backend.evals.planner_metrics import score_case
from backend.evals.run_codegen_eval import (
    RESULTS_DIR,
    SCAFFOLD,
    _check_reachable,
    _collect_results,
    _count_retries,
    _install_retry_counter,
    _load_inputs_golden,
    _login_demo_session,
    _run_playwright,
)

REPO = Path(__file__).resolve().parents[2]
DOC = REPO / "docs" / "evals" / "coding-agent-backend.md"
TENANT = "00000000-0000-0000-0000-000000000001"
DEFAULT_GENERATE = "api=all,acp=all,headless-claude=4"
ALL_BACKENDS = ("api", "acp", "headless-claude")


def parse_generate_scope(text: str, backends: list[str]) -> dict[str, int | None]:
    """'api=all,acp=all,headless-claude=4' -> {backend: card limit or None for all}."""
    scope: dict[str, int | None] = {}
    for part in filter(None, (p.strip() for p in text.split(","))):
        name, _, n = part.partition("=")
        if name not in ALL_BACKENDS or n not in ("all", *(str(i) for i in range(1, 100))):
            raise SystemExit(f"bad --generate entry {part!r}; use backend=all or backend=N for {ALL_BACKENDS}")
        if name in backends:
            scope[name] = None if n == "all" else int(n)
    return scope


class ApiCost:
    """Collects the product's own per-call cost record (llm/cost.py: tokens x its price table,
    an ESTIMATE) for the api backend. Steps run one at a time, so each step takes what accrued."""

    def __init__(self) -> None:
        self.usd = 0.0
        self.tokens = 0
        self.seen = False

    def install(self) -> None:
        from backend.src.llm import client, cost

        real = client.record_llm_call

        async def recording(tenant_id, feature, model, input_tokens, output_tokens, *a, **kw):  # noqa: ANN001
            self.usd += cost._estimate_usd(model, input_tokens, output_tokens)
            self.tokens += int(input_tokens) + int(output_tokens)
            self.seen = True
            return await real(tenant_id, feature, model, input_tokens, output_tokens, *a, **kw)

        client.record_llm_call = recording

    def take(self) -> tuple[float | None, int]:
        out = (self.usd if self.seen else None), self.tokens
        self.usd, self.tokens, self.seen = 0.0, 0, False
        return out


def make_backend(bid: str, step_budget: float):
    if bid == "api":
        from backend.src.authoring.api_backend import ApiBackend

        return ApiBackend()
    if bid == "acp":
        from backend.src.authoring.acp.backend import AcpBackend

        return AcpBackend()
    from backend.src.authoring.headless.backend import HeadlessClaudeBackend
    from backend.src.authoring.headless.settings import HeadlessSettings

    return HeadlessClaudeBackend(HeadlessSettings(max_budget_usd=step_budget))


async def timed_step(coro, bid: str, api_cost: ApiCost, budget: lib.Budget) -> tuple[Any, dict[str, Any]]:
    """Run one backend call; returns (StepResult | None, metadata). Never raises except BudgetExceeded."""
    budget.check()
    started = time.monotonic()
    meta: dict[str, Any] = {"error": None, "model": None, "tool_calls": None, "denied": None, "violation": None}
    result = None
    try:
        result = await coro
    except Exception as e:  # a failed step is a result, not a crash
        meta["error"] = f"{type(e).__name__}: {e}"[:300]
        if "not restricted to qa-tools" in str(e):
            meta["violation"] = str(e)[:200]
    meta["seconds"] = round(time.monotonic() - started, 1)
    if bid == "api":
        usd, tokens = api_cost.take()
        meta.update(cost_usd=usd, tokens=tokens, cost_source="estimated" if usd is not None else "unknown")
        meta["model"] = result.provenance.model_id if result else None
    else:
        usage = result.usage if result else None
        prov = result.provenance if result else None
        model = prov.model_id if prov else None
        usd, source = lib.step_cost(usage, model)
        meta.update(cost_usd=usd, tokens=(usage or {}).get("totalTokens", 0), cost_source=source, model=model)
        if prov:
            meta.update(tool_calls=prov.tool_call_count, denied=prov.denied_tool_requests)
    budget.add(meta["cost_usd"])
    return result, meta


async def run_plan(bid, backend, cases, api_cost, budget) -> dict[str, Any]:
    from backend.src.authoring.types import PlanInput

    out, stopped = [], None
    for case in cases:
        try:
            budget.check()
        except lib.BudgetExceeded as e:
            stopped = str(e)
            break
        inp = PlanInput(session=None, tenant_id=TENANT, feature_area=case["feature_area"], doc_version=case["doc_version"],
                        context={"chunks": case["chunks"], "bugs": case["bugs"]})
        res, meta = await timed_step(backend.plan(inp), bid, api_cost, budget)
        scored = score_case(res.value, case) if res else {"name": case["name"]}
        out.append({**scored, "name": case["name"], **meta})
        print(f"  plan[{bid}] {case['name']}: " + (meta["error"] or f"{scored['cards']} cards, {meta['seconds']}s, ${meta['cost_usd']}"), flush=True)
    return {**lib.plan_section(out), "stopped": stopped}


async def run_generate(bid, backend, cards, registry, env_url, storage_state, api_cost, budget, spec_dir: Path) -> dict[str, Any]:
    from backend.src.agents.generator.codegen import UnsafeGeneratedCodeError, rebase_scaffold_imports, safe_filename
    from backend.src.authoring.types import GenerateInput

    rows, stopped = [], None
    for card in cards:
        try:
            budget.check()
        except lib.BudgetExceeded as e:
            stopped = str(e)
            break
        row = {"test_id": card["test_id"], "traceability": card["traceability"], "generated": False, "passed": False,
               "traced": False, "retried": False, "file": None, "error": None}
        retries_before = _count_retries()
        inp = GenerateInput(tenant_id=TENANT, test_card=card, registry=registry,
                            base_url=None if bid == "api" else env_url,
                            storage_state_path=None if bid == "api" else str(storage_state))
        res, meta = await timed_step(backend.generate(inp), bid, api_cost, budget)
        row.update({k: meta[k] for k in ("seconds", "tokens", "cost_usd", "cost_source", "model", "tool_calls", "denied", "violation")})
        if res:
            fname = safe_filename(card["test_id"], card["title"])
            (spec_dir / fname).write_text(rebase_scaffold_imports(res.value), encoding="utf-8", newline="\n")
            row.update(generated=True, file=fname, traced=not re.search(r"Source AC\s*: UNLINKED", res.value))
        else:
            row["error"] = meta["error"]
        row["retried"] = bid == "api" and _count_retries() > retries_before
        rows.append(row)
        print(f"  generate[{bid}] {card['test_id']}: " + (row["error"] or f"spec written, {meta['seconds']}s, ${meta['cost_usd']}"), flush=True)
    return {"rows": rows, "stopped": stopped}


def run_specs(spec_dir: Path, rows: list[dict[str, Any]], base_url: str, storage_state: Path) -> None:
    report = Path(tempfile.gettempdir()) / f"backend-eval-{uuid.uuid4().hex[:8]}.json"
    try:
        if any(r["generated"] for r in rows):
            _run_playwright(spec_dir, base_url, storage_state, report)
        results = _collect_results(report)
        for r in rows:
            if r["generated"]:
                res = results.get(r["file"])
                r["passed"] = bool(res and res["passed"])
                if res and not res["passed"]:
                    r["error"] = res["error"]
                elif res is None:
                    r["error"] = "spec produced no result (failed to load?)"
        if any(r["generated"] and not r["passed"] for r in rows):  # one rerun separates flakes from real failures
            _run_playwright(spec_dir, base_url, storage_state, report)
            again = _collect_results(report)
            for r in rows:
                if r["generated"] and not r["passed"] and again.get(r["file"], {}).get("passed"):
                    r["passed_on_rerun"] = True
    finally:
        report.unlink(missing_ok=True)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backends", default=",".join(ALL_BACKENDS))
    ap.add_argument("--generate", default=DEFAULT_GENERATE, help="cards per backend, e.g. api=all,acp=all,headless-claude=4")
    ap.add_argument("--plan-cases", help="comma-separated planner case names (default: all)")
    ap.add_argument("--budget-usd", type=float, default=10.0, help="stop before the next step once this much is spent")
    ap.add_argument("--step-budget-usd", type=float, default=0.75, help="per-step cap for headless-claude (--max-budget-usd)")
    ap.add_argument("--base-url")
    ap.add_argument("--smoke", action="store_true", help="1 plan case + 2 cards per backend; no doc written")
    ap.add_argument("--no-plan", action="store_true")
    ap.add_argument("--no-generate", action="store_true")
    args = ap.parse_args()

    backends = [b for b in args.backends.split(",") if b]
    if any(b not in ALL_BACKENDS for b in backends):
        raise SystemExit(f"--backends must be from {ALL_BACKENDS}")
    if any(b != "api" for b in backends) and os.environ.get("QA_REAL_AGENT") != "1":
        raise SystemExit("this runs real agent sessions; set QA_REAL_AGENT=1 to confirm (local only)")

    cases = build_cases()
    if args.smoke:
        cases = [c for c in cases if c["name"] == "checkout"]
    elif args.plan_cases:
        cases = [c for c in cases if c["name"] in args.plan_cases.split(",")]
    scope = parse_generate_scope(args.generate, backends)
    env, all_cards, registry = _load_inputs_golden(None)
    if args.base_url:
        env.url = args.base_url.rstrip("/")

    api_cost, budget = ApiCost(), lib.Budget(args.budget_usd)
    api_cost.install()
    _install_retry_counter()
    if scope and not args.no_generate:
        _check_reachable(env.url)
        storage_state = await _login_demo_session(env.url)
    results: dict[str, Any] = {"run_at": time.strftime("%Y-%m-%d %H:%M:%S"), "smoke": args.smoke, "budget_usd": args.budget_usd,
                               "spent_usd": 0.0, "aborted": None, "backends": {}}
    kept = RESULTS_DIR / "backend-specs"
    shutil.rmtree(kept, ignore_errors=True)
    try:
        for bid in backends:
            backend = make_backend(bid, args.step_budget_usd)
            info = await backend.describe()
            entry: dict[str, Any] = {"info": {"auth_mode": info.auth_mode, "model": info.model_id,
                                              "agent": f"{info.agent.name} {info.agent.version}" if info.agent else None},
                                     "plan": None, "generate": None, "restriction_violations": []}
            results["backends"][bid] = entry
            try:
                if not args.no_plan:
                    print(f"== {bid}: plan", flush=True)
                    entry["plan"] = await run_plan(bid, backend, cases, api_cost, budget)
                if bid in scope and not args.no_generate:
                    n = 2 if args.smoke else scope[bid]
                    cards = all_cards[:n] if n else all_cards
                    print(f"== {bid}: generate {len(cards)} cards", flush=True)
                    spec_dir = SCAFFOLD / "tests" / f"_eval_{bid}_{int(time.time())}"
                    spec_dir.mkdir(parents=True)
                    try:
                        gen = await run_generate(bid, backend, cards, registry, env.url, storage_state, api_cost, budget, spec_dir)
                        await asyncio.to_thread(run_specs, spec_dir, gen["rows"], env.url, storage_state)
                        entry["generate"] = {**lib.generate_section(gen["rows"]), "stopped": gen["stopped"]}
                    finally:
                        dest = kept / bid
                        shutil.rmtree(dest, ignore_errors=True)
                        if spec_dir.exists():
                            kept.mkdir(parents=True, exist_ok=True)
                            shutil.copytree(spec_dir, dest)
                        shutil.rmtree(spec_dir, ignore_errors=True)
                stops = [x["stopped"] for x in (entry["plan"], entry["generate"]) if x and x.get("stopped")]
                if stops:
                    results["aborted"] = stops[0]
                    print(f"STOPPED: {stops[0]}", flush=True)
                    break
            finally:
                await backend.dispose()
                for step in ("plan", "generate"):
                    if entry[step]:
                        items = entry[step]["cases"] if step == "plan" else entry[step]["rows"]
                        entry["restriction_violations"] += [i["violation"] for i in items if i.get("violation")]
                models = [i["model"] for step in ("plan", "generate") if entry[step]
                          for i in (entry[step]["cases"] if step == "plan" else entry[step]["rows"]) if i.get("model")]
                if models and not entry["info"]["model"]:
                    entry["info"]["model"] = max(set(models), key=models.count)
    finally:
        results["spent_usd"] = round(budget.spent, 3)

    RESULTS_DIR.mkdir(exist_ok=True)
    name = "backend-eval-smoke.json" if args.smoke else "backend-eval-latest.json"
    (RESULTS_DIR / name).write_text(json.dumps(results, indent=2), encoding="utf-8")
    report = lib.render_markdown(results)
    print("\n" + report)
    if not args.smoke:
        DOC.parent.mkdir(parents=True, exist_ok=True)
        DOC.write_text(report, encoding="utf-8")
    verdict = lib.verdicts(results)
    bad = [b for b, v in verdict.items() if any(x[0] == "FAIL" for x in v.values())]
    return 1 if bad or results["aborted"] else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
