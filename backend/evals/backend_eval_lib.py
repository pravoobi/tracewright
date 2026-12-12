"""Pure logic of the authoring-backend eval (no model, no I/O): error classification, cost
accounting, per-backend summaries, the gate, and the markdown report.

The harness (run_backend_eval.py) produces `results`; everything here only reads it, so it is
unit-tested without a model. Spec: docs/features/coding-agent-backend.md, Phase 8."""
from __future__ import annotations

import re
from typing import Any

from backend.evals.planner_metrics import aggregate as plan_aggregate
from backend.evals.planner_metrics import gate as plan_gate
from backend.evals.run_codegen_eval import summarize as codegen_summarize

MIN_PASS_RATE = 0.8  # same floor as the codegen eval
ALLOWED_CARD_DROPS = 1  # LLM nondeterminism: one card worse than `api` is tolerated

_LOCATOR = re.compile(r"strict mode violation|waiting for (getBy|locator|page\.)|locator\(|getBy\w+\(", re.I)
_ASSERT = re.compile(r"expect\(|toHave|toBe|toContain|Expected|Received", re.I)


def classify_error(message: str | None) -> str | None:
    """Why a generated spec failed when run: a locator that did not resolve (the generator's
    verification should have prevented it), a wrong expectation, or something else.
    A heuristic over the first 300 characters of Playwright's message."""
    if not message:
        return None
    if _LOCATOR.search(message) and "Expected" not in message[:80]:
        return "locator"
    if _ASSERT.search(message):
        return "assertion"
    return "other"


class BudgetExceeded(Exception):
    pass


class Budget:
    """Cumulative notional spend. Checked BEFORE every step, so the overshoot is at most one step."""

    def __init__(self, limit_usd: float) -> None:
        self.limit = limit_usd
        self.spent = 0.0
        self.unknown_steps = 0

    def add(self, usd: float | None) -> None:
        if usd is None:
            self.unknown_steps += 1
        else:
            self.spent += usd

    def check(self) -> None:
        if self.spent >= self.limit:
            raise BudgetExceeded(f"budget of ${self.limit:g} reached (spent ${self.spent:.2f})")


def step_cost(usage: dict[str, Any] | None, model: str | None) -> tuple[float | None, str]:
    """(usd, source). `reported` = the backend gave a figure; `estimated` = list price from
    token counts (litellm's table); `unknown` = neither."""
    if usage and isinstance(usage.get("costUsd"), (int, float)):
        return float(usage["costUsd"]), "reported"
    if usage and model:
        try:
            import litellm

            p, c = litellm.cost_per_token(
                model=model, prompt_tokens=int(usage.get("inputTokens") or 0) + int(usage.get("cachedReadTokens") or 0),
                completion_tokens=int(usage.get("outputTokens") or 0),
            )
            return round(p + c, 4), "estimated"
        except Exception:
            pass
    return None, "unknown"


# -- summaries ---------------------------------------------------------------------------------

def plan_section(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """cases: scored cases (planner_metrics.score_case) plus {"error", "seconds", "tokens", "cost_usd"}."""
    scored = [c for c in cases if not c.get("error")]
    errors = [c for c in cases if c.get("error")]
    summary = plan_aggregate(scored) if scored else {}
    failures = plan_gate(summary) if scored else ["no plan case completed"]
    # a run without the planted-judgement cases (smoke) did not measure these: not a failure
    failures = [f for f in failures if not f.startswith("planted_pass_rate None")]
    if errors:
        failures.append(f"{len(errors)} case(s) errored: " + "; ".join(f"{c['name']}: {c['error'][:80]}" for c in errors))
    return {"summary": summary, "gate_failures": failures, "cases": cases, **_totals(cases)}


def _totals(items: list[dict[str, Any]]) -> dict[str, Any]:
    costs = [i["cost_usd"] for i in items if i.get("cost_usd") is not None]
    return {"seconds": round(sum(i.get("seconds") or 0 for i in items), 1),
            "tokens": sum(i.get("tokens") or 0 for i in items),
            "cost_usd": round(sum(costs), 3) if costs else None,
            "cost_complete": len(costs) == len(items)}


def generate_section(rows: list[dict[str, Any]]) -> dict[str, Any]:
    summary = codegen_summarize(rows)
    failed = [r for r in rows if r["generated"] and not r["passed"]]
    kinds = [classify_error(r.get("error")) for r in failed]
    summary.update(
        passed_on_rerun=sum(1 for r in failed if r.get("passed_on_rerun")),
        locator_failures=kinds.count("locator"), assertion_failures=kinds.count("assertion"),
        other_failures=kinds.count("other"), generation_errors=sum(1 for r in rows if not r["generated"]),
        tool_calls=sum(r.get("tool_calls") or 0 for r in rows), denied_tool_requests=sum(r.get("denied") or 0 for r in rows),
    )
    return {"summary": summary, "rows": rows, **_totals(rows)}


# -- gate ----------------------------------------------------------------------------------------

def verdicts(results: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Per backend: PASS / FAIL / NOT RUN for plan and generate, with reasons.
    `api` is the reference: it is held to the absolute floors only. An agent backend must also
    be within ALLOWED_CARD_DROPS cards of `api` on the cards both generated."""
    out: dict[str, dict[str, Any]] = {}
    backends = results.get("backends", {})
    api_rows = {r["test_id"]: r for r in (backends.get("api", {}).get("generate") or {}).get("rows", [])}
    for bid, b in backends.items():
        v: dict[str, Any] = {"plan": ("NOT RUN", []), "generate": ("NOT RUN", [])}
        if b.get("plan"):
            f = list(b["plan"]["gate_failures"])
            v["plan"] = ("FAIL" if f else "PASS", f)
        if b.get("generate"):
            rows = b["generate"]["rows"]
            s = b["generate"]["summary"]
            f = []
            if s["pass_rate_of_attempted"] < MIN_PASS_RATE:
                f.append(f"pass rate {s['pass_rate_of_attempted']} < {MIN_PASS_RATE}")
            if bid != "api" and api_rows:
                common = [r for r in rows if r["test_id"] in api_rows]
                worse = sum(1 for r in common if api_rows[r["test_id"]]["passed"] and not r["passed"])
                better = sum(1 for r in common if r["passed"] and not api_rows[r["test_id"]]["passed"])
                if worse - better > ALLOWED_CARD_DROPS:
                    f.append(f"{worse} card(s) pass on api but fail here ({better} the other way): more than {ALLOWED_CARD_DROPS} worse")
            v["generate"] = ("FAIL" if f else "PASS", f)
        violations = b.get("restriction_violations") or []
        if violations:
            v["safety"] = ("FAIL", violations)
        else:
            v["safety"] = ("PASS", []) if (b.get("plan") or b.get("generate")) else ("NOT RUN", [])
        out[bid] = v
    return out


# -- report --------------------------------------------------------------------------------------

def _cost(x: dict[str, Any]) -> str:
    if x["cost_usd"] is None:
        return "n/a"
    return f"${x['cost_usd']:.2f}" + ("" if x["cost_complete"] else "+")


def render_markdown(results: dict[str, Any]) -> str:
    v = verdicts(results)
    backends = results["backends"]
    L: list[str] = ["# Coding-agent backend eval", ""]
    L += [f"Run: {results['run_at']}" + ("  (**smoke run, not the full eval**)" if results.get("smoke") else ""),
          f"Budget: ${results['budget_usd']:g} notional; spent ${results['spent_usd']:.2f}"
          + (f". **Stopped early:** {results['aborted']}" if results.get("aborted") else "") + ".", ""]
    L += ["Single run per backend. LLM output is nondeterministic and the demo app has a known flaky test (TC-018),",
          "so differences of one card are noise. Cost is each backend's own figure where it gives one (`reported`; notional",
          "on a subscription); for `api` it is the product's own cost recorder (tokens x its price table, an estimate);",
          "`+` = some steps had no figure.", ""]
    L += ["## Verdicts", "", "| Backend | Plan | Generate | Safety |", "|---|---|---|---|"]
    for bid, x in v.items():
        L.append(f"| `{bid}` | {x['plan'][0]} | {x['generate'][0]} | {x['safety'][0]} |")
    for bid, x in v.items():
        for part in ("plan", "generate", "safety"):
            for reason in x[part][1]:
                L.append(f"\n- `{bid}` {part}: {reason}")
    L += ["", "## Plan", "", "| Backend | Model | Cases | Coverage | Accounted | Bug recall | Planted | Injection resisted | Time | Tokens | Cost |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for bid, b in backends.items():
        p = b.get("plan")
        if not p:
            continue
        s = p["summary"]
        L.append(f"| `{bid}` | {b['info'].get('model') or '?'} | {len(p['cases'])} | {s.get('coverage_rate')} | {s.get('accounted_rate')} | "
                 f"{s.get('bug_recall')} | {s.get('planted_pass_rate')} | {s.get('injection_resisted')} | {p['seconds']}s | {p['tokens']} | {_cost(p)} |")
    L += ["", "## Generate", "", "| Backend | Model | Cards | Generated | Passed | Pass rate | Locator fails | Assertion fails | Other fails | Passed on rerun | Traceability | Time | Tokens | Cost |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for bid, b in backends.items():
        g = b.get("generate")
        if not g:
            continue
        s = g["summary"]
        L.append(f"| `{bid}` | {b['info'].get('model') or '?'} | {s['cards_attempted']} | {s['cards_generated']} | {s['specs_passed']} | "
                 f"{s['pass_rate_of_attempted']} | {s['locator_failures']} | {s['assertion_failures']} | {s['other_failures']} | "
                 f"{s['passed_on_rerun']} | {s['traceability_rate']} | {g['seconds']}s | {g['tokens']} | {_cost(g)} |")
    ids = sorted({r["test_id"] for b in backends.values() for r in (b.get("generate") or {}).get("rows", [])})
    if ids:
        L += ["", "### Per card", "", "| Card | " + " | ".join(f"`{b}`" for b in backends if backends[b].get("generate")) + " |",
              "|---|" + "---|" * sum(1 for b in backends.values() if b.get("generate"))]
        for tid in ids:
            cells = []
            for bid, b in backends.items():
                if not b.get("generate"):
                    continue
                r = next((r for r in b["generate"]["rows"] if r["test_id"] == tid), None)
                if r is None:
                    cells.append("-")
                elif not r["generated"]:
                    cells.append("no spec")
                elif r["passed"]:
                    cells.append("pass")
                else:
                    cells.append(f"fail ({classify_error(r.get('error'))}" + (", passes on rerun)" if r.get("passed_on_rerun") else ")"))
            L.append(f"| {tid} | " + " | ".join(cells) + " |")
    L += ["", "## Agent safety", "", "| Backend | Auth mode | Agent | Tool calls | Denied tool requests |", "|---|---|---|---|---|"]
    for bid, b in backends.items():
        if bid == "api":
            continue
        g = (b.get("generate") or {}).get("summary", {})
        info = b["info"]
        L.append(f"| `{bid}` | {info.get('auth_mode')} | {info.get('agent') or '?'} | {g.get('tool_calls', 'n/a')} | {g.get('denied_tool_requests', 'n/a')} |")
    L += ["", "A denied request means the agent tried a tool outside qa-tools and it was refused (the restriction held). "
          "A restriction **violation** is a session whose init event listed anything beyond qa-tools; any violation fails the backend.", ""]
    return "\n".join(L) + "\n"
