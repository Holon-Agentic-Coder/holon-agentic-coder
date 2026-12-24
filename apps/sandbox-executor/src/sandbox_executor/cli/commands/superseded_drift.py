from __future__ import annotations

import argparse
import functools
import json
import sys
from pathlib import Path

import sandbox_executor.orchestration.superseded_drift as drift_check
from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.orchestration.superseded_pr_gh import (
    GhRunner,
    read_open_pull_requests,
    read_replacement,
    worktree_runner,
)
from sandbox_executor.orchestration.superseded_prs import superseded_records

ORDER = 77
EXIT_CLEAN = 0
EXIT_DRIFT = 1
EXIT_UNREADABLE = 2
_LIST_FAILED_MESSAGE = "superseded-drift: cannot list open pull requests"
_HELP = (
    "Report open pull requests whose superseding replacement is already merged or closed (read-only: "
    "no comment, close or branch change)."
)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("superseded-drift", help=_HELP, description=_HELP)
    add_target_worktree_option(
        parser, default=".", help="Git worktree whose GitHub repository is checked (default: current directory)."
    )
    parser.add_argument("--json", action="store_true", help="Print the drift payload as JSON.")
    parser.set_defaults(_run=run)


def _replacement_state(gh: GhRunner, number: int) -> str | None:
    snapshot = read_replacement(gh, number)
    return None if snapshot is None else snapshot.state


def _print_report(report: drift_check.DriftReport, as_json: bool) -> None:
    if as_json:
        payload = {"drift": [found.to_dict() for found in report.drift], "unreadable": list(report.unreadable)}
        print(json.dumps(payload, sort_keys=True))
    else:
        for found in report.drift:
            print(found.describe())
    for number in report.unreadable:
        print(f"superseded-drift: cannot read the state of #{number}", file=sys.stderr)


def _exit_code(report: drift_check.DriftReport) -> int:
    if report.drift:
        return EXIT_DRIFT
    return EXIT_UNREADABLE if report.unreadable else EXIT_CLEAN


def run(args: argparse.Namespace) -> int:
    gh = worktree_runner("gh", Path(args.target_worktree))
    open_pull_requests = read_open_pull_requests(gh)
    if open_pull_requests is None:
        raise SystemExit(_LIST_FAILED_MESSAGE)
    report = drift_check.superseded_drift(
        superseded_records(open_pull_requests), functools.partial(_replacement_state, gh)
    )
    _print_report(report, args.json)
    return _exit_code(report)
