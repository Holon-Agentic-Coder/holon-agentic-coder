from __future__ import annotations

import argparse
import functools
import json
from pathlib import Path

import sandbox_executor.orchestration.superseded_status as status_view
from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.orchestration.superseded_pr_gh import (
    GhRunner,
    read_open_pull_requests,
    read_replacement,
    worktree_runner,
)
from sandbox_executor.orchestration.superseded_prs import superseded_records

ORDER = 78
EXIT_OK = 0
_LIST_FAILED_MESSAGE = "superseded-status: cannot list open pull requests"
_HELP = (
    "List open pull requests recorded as superseded with the state of each replacement (read-only: "
    "no comment, close, prune or card move)."
)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("superseded-status", help=_HELP, description=_HELP)
    add_target_worktree_option(
        parser, default=".", help="Git worktree whose GitHub repository is read (default: current directory)."
    )
    parser.add_argument("--json", action="store_true", help="Print the status rows as JSON.")
    parser.set_defaults(_run=run)


def _replacement_state(gh: GhRunner, number: int) -> str | None:
    snapshot = read_replacement(gh, number)
    return None if snapshot is None else snapshot.state


def _print_rows(rows: tuple[status_view.SupersededStatusRow, ...], as_json: bool) -> None:
    if as_json:
        print(json.dumps({"superseded": [row.to_dict() for row in rows]}, sort_keys=True))
        return
    for row in rows:
        print(row.describe())


def run(args: argparse.Namespace) -> int:
    gh = worktree_runner("gh", Path(args.target_worktree))
    open_pull_requests = read_open_pull_requests(gh)
    if open_pull_requests is None:
        raise SystemExit(_LIST_FAILED_MESSAGE)
    rows = status_view.superseded_status(
        superseded_records(open_pull_requests), functools.partial(_replacement_state, gh)
    )
    _print_rows(rows, args.json)
    return EXIT_OK
