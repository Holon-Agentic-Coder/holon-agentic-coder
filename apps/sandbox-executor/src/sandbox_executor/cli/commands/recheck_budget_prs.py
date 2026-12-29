from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict

from sandbox_executor.cli.commands._flow_launch_options import _pull_request_number
from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.orchestration.budget_merge_recheck import (
    RecheckError,
    RecheckReport,
    RecheckResult,
    recheck_open_prs,
)

ORDER = 81
EXIT_OK = 0
EXIT_RERUN_NEEDED = 1
_HELP = (
    "Re-check open pull requests against the module budget of the current base, each merged with that base "
    "(read-only: no checkout, no fetch, no restart). Fetch the base and every pull request head first, because this "
    "command contacts no remote."
)


def _pull_request_target(value: str) -> tuple[int, str]:
    number, separator, ref = value.partition(":")
    if not separator or not ref.strip():
        raise argparse.ArgumentTypeError(f"expected <number>:<ref>, got {value!r}")
    return _pull_request_number(number), ref.strip()


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("recheck-budget-prs", help=_HELP, description=_HELP)
    add_target_worktree_option(
        parser, default=".", help="Git worktree whose fetched refs are read (default: current directory)."
    )
    parser.add_argument(
        "--base-ref", default="origin/main", help="Base each pull request is merged with (default: origin/main)."
    )
    parser.add_argument(
        "--old-base",
        default=None,
        help="Base before the merge; when no hygiene configuration changed since then, no pull request is checked.",
    )
    parser.add_argument(
        "--pr",
        action="append",
        type=_pull_request_target,
        metavar="NUMBER:REF",
        default=None,
        help="Open pull request number and its fetched head ref or commit. May be repeated.",
    )
    parser.add_argument(
        "--config-path",
        default=MODULE_BUDGET_CONFIG,
        help=f"Repository-relative module budget configuration (default: {MODULE_BUDGET_CONFIG}).",
    )
    parser.add_argument("--json", action="store_true", help="Print the report as one JSON object.")
    parser.set_defaults(_run=run)


def _describe_result(result: RecheckResult) -> list[str]:
    label = f"PR #{result.pr_number}"
    lines = [
        f"{label}: {violation.path} has {violation.lines} lines, limit {violation.limit}; "
        f"rerun_from={result.rerun_from}"
        for violation in result.violations
    ]
    if result.detail:
        lines.append(f"{label}: {result.status}: {result.detail}")
    return lines


def _print_report(report: RecheckReport, as_json: bool) -> None:
    if as_json:
        print(json.dumps({**asdict(report), "passed": report.passed}, sort_keys=True))
        return
    for result in report.results:
        for line in _describe_result(result):
            print(line)
    print(report.summary)


def run(args: argparse.Namespace) -> int:
    try:
        report = recheck_open_prs(args.target_worktree, args.base_ref, args.pr or [], args.old_base, args.config_path)
    except RecheckError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}))
        else:
            print(f"recheck-budget-prs: {exc}", file=sys.stderr)
        return EXIT_RERUN_NEEDED
    _print_report(report, args.json)
    return EXIT_OK if report.passed else EXIT_RERUN_NEEDED
