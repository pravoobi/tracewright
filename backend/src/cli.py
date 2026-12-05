"""`qa` command line. Run as: uv run python -m backend.src.cli doctor [--json]

(The backend is not an installed package yet, so there is no `qa` console script.)"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from backend.src.doctor.types import Report

_MARK = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}


def render(report: Report) -> str:
    lines = [f"qa doctor (deployment: {report.deployment})", ""]
    for c in report.checks:
        lines.append(f"[{_MARK[c.status]}] {c.title}: {c.message}")
        if c.fix and c.status != "pass":
            lines.append(f"       fix: {c.fix}")
    fails = sum(c.status == "fail" for c in report.checks)
    warns = sum(c.status == "warn" for c in report.checks)
    lines += ["", f"{'FAILED' if fails else 'OK'}: {fails} failed, {warns} warnings, {len(report.checks)} checks"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qa")
    sub = parser.add_subparsers(dest="command", required=True)
    doctor = sub.add_parser("doctor", help="preflight checks for the authoring backends")
    doctor.add_argument("--json", action="store_true", help="machine-readable output (CI preflight)")
    args = parser.parse_args(argv)

    if args.command == "doctor":
        # Mirror the server: litellm loads .env into os.environ on import, which is how a
        # key from .env reaches the agent's environment. Do the same so doctor sees it.
        from dotenv import load_dotenv

        load_dotenv()
        from backend.src.doctor.runner import build_context, run_doctor

        report = asyncio.run(run_doctor(build_context()))
        print(json.dumps(report.to_dict(), indent=2) if args.json else render(report))
        return 0 if report.ok else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
