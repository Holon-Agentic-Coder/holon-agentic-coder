from __future__ import annotations

import argparse
import json
from pathlib import Path

from sandbox_executor.orchestration import StaticLaunchReport, run_static_launch_check

ORDER = 70


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "launch-check",
        help="Validate an intent file deterministically with zero LLM calls (schema, scope AST sanity, "
        "line-budget headroom, and open-PR file overlap).",
    )
    parser.add_argument("intent_file", help="Path to the intent JSON file to validate.")
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="Run only the deterministic static checks (the default and only mode; no LLM is dispatched).",
    )
    parser.add_argument(
        "--target-worktree",
        default=None,
        help="Repository root the intent scope resolves against (default: current directory).",
    )
    parser.add_argument("--json", action="store_true", help="Emit the launch report as JSON.")
    parser.set_defaults(_run=run)


def _repo_root(args: argparse.Namespace) -> Path:
    return Path(args.target_worktree) if args.target_worktree else Path.cwd()


def _print_human_report(report: StaticLaunchReport) -> None:
    verdict = "ok" if report.ok else "blocked"
    print(f"launch-check {report.intent_path}: {verdict}")
    for error in report.errors:
        print(f"  error: {error}")
    for warning in report.warnings:
        print(f"  warning: {warning}")


def run(args: argparse.Namespace) -> int:
    report = run_static_launch_check(args.intent_file, _repo_root(args))
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        _print_human_report(report)
    return 0 if report.ok else 1
