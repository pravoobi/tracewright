"""`qa` command line. Run as: uv run python -m backend.src.cli <doctor|mcp|init> ...

(The backend is not an installed package yet, so there is no `qa` console script.)"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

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


def run_init(args: argparse.Namespace) -> int:
    from backend.src.dev_mcp import register

    if not args.tenant_id:
        print("qa init: --tenant-id (or QA_MCP_TENANT_ID) is required", file=sys.stderr)
        return 2
    entry = register.server_entry(args.tenant_id, args.environment_id, args.base_url)
    clients = list(register.CLIENT_FILES) if args.client == "all" else [args.client]
    project = Path(args.dir).resolve()
    changes = []
    try:
        for c in clients:
            changes.append(register.plan(c, project, entry))
    except register.RegisterError as e:
        print(f"qa init: {e}", file=sys.stderr)
        return 1
    skipped = 0
    for ch in changes:
        if ch.status == "unchanged":
            print(f"[ok]      {ch.path}: already registered")
            continue
        print(ch.diff())
        if args.dry_run:
            print(f"[dry-run] would {'create' if ch.status == 'created' else 'update'} {ch.path}")
            continue
        if not args.yes:
            if not sys.stdin.isatty():
                print(f"[skipped] {ch.path}: not interactive; re-run with --yes")
                skipped += 1
                continue
            if input(f"Write {ch.path}? [y/N] ").strip().lower() not in ("y", "yes"):
                print(f"[skipped] {ch.path}")
                continue
        register.apply(ch)
        print(f"[written] {ch.path}")
    if any(c.status != "unchanged" for c in changes) and not args.dry_run:
        print("\nNote: these entries hold an absolute Python path and your tenant id. If the file is "
              "committed, teammates will need their own `qa init`; consider adding it to .gitignore.")
    return 1 if skipped else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qa")
    sub = parser.add_subparsers(dest="command", required=True)
    doctor = sub.add_parser("doctor", help="preflight checks for the authoring backends")
    doctor.add_argument("--json", action="store_true", help="machine-readable output (CI preflight)")
    sub.add_parser("mcp", help="run the developer MCP server on stdio (started by your MCP client)")
    init = sub.add_parser("init", help="register `qa mcp` in Claude Code / Cursor / Codex config files")
    init.add_argument("--client", choices=["claude", "cursor", "codex", "all"], default="all")
    init.add_argument("--tenant-id", default=os.environ.get("QA_MCP_TENANT_ID"), help="tenant the server reads for")
    init.add_argument("--environment-id", help="environment for explore_page / verify_locator (stored auth session)")
    init.add_argument("--base-url", help="origin explore_page / verify_locator are confined to")
    init.add_argument("--dir", default=".", help="project directory holding the client config files")
    init.add_argument("--yes", action="store_true", help="write without asking")
    init.add_argument("--dry-run", action="store_true", help="show the changes, write nothing")
    args = parser.parse_args(argv)

    if args.command == "mcp":
        from dotenv import load_dotenv

        load_dotenv()  # stdout belongs to the MCP protocol: nothing may print there
        from backend.src.dev_mcp.server import main as serve

        asyncio.run(serve())
        return 0
    if args.command == "init":
        return run_init(args)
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
