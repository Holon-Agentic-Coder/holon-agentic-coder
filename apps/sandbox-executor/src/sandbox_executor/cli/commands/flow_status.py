from __future__ import annotations

import argparse
import json
import os
import sys

from sandbox_executor import flow_run_log, flow_run_rows
from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.flow.sub_intent_records import _list_known_sub_intents

ORDER = 155
_NO_FLOW_RUNS_MESSAGE = "no flow runs recorded."


def _positive_int(value: str) -> int:
    # why: a zero or negative --tail would silently print an empty tail, so the parser rejects it up front.
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"--tail must be a positive integer, got {number}")
    return number


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "flow-status",
        help="List recorded flow runs and sub-intent branches, or tail a flow's per-slug log.",
    )
    parser.add_argument(
        "slug",
        nargs="?",
        default=None,
        help="Print the tail of this slug's flow log instead of listing all runs.",
    )
    parser.add_argument(
        "--tail",
        type=_positive_int,
        default=40,
        help="Number of log lines to print for a slug (default: 40).",
    )
    add_target_worktree_option(parser, default=".")
    parser.set_defaults(_run=run)


def run(args: argparse.Namespace) -> int:
    log_directory = flow_run_log.resolve_flow_log_directory(args)
    if log_directory is None:
        print(_NO_FLOW_RUNS_MESSAGE)
        return 0
    if args.slug:
        return _print_slug_log_tail(args, log_directory)
    _print_latest_run_per_slug(log_directory)
    _print_sub_intent_branches(args.target_worktree)
    return 0


def _print_sub_intent_branches(worktree: str) -> None:
    try:
        records = _list_known_sub_intents(worktree)
    except OSError as exc:
        print(f"Warning: could not list the sub-intent branches: {exc}", file=sys.stderr)
        return
    for record in records:
        # why: the slug is free text from a branch's ledger, and quoting keeps control characters off the terminal
        print(f"{record.branch}  sub_intent={json.dumps(record.slug)}")


def _print_latest_run_per_slug(log_directory: str) -> None:
    rows = flow_run_rows.read_run_rows(log_directory)
    if not rows:
        print(_NO_FLOW_RUNS_MESSAGE)
        return
    latest_per_slug = {str(row["slug"]): row for row in rows}
    newest_first = sorted(latest_per_slug.values(), key=lambda row: str(row["started_at"]), reverse=True)
    for row in newest_first:
        print(
            f"{row['slug']}  attempt={row['attempt']}  exit_code={row['exit_code']}  "
            f"halt_kind={row['halt_kind']}  started_at={row['started_at']}  ended_at={row['ended_at']}"
        )


def _print_slug_log_tail(args: argparse.Namespace, log_directory: str) -> int:
    rows = flow_run_rows.read_run_rows(log_directory)
    recorded = any(str(row["slug"]) == args.slug for row in rows)
    log_path = os.path.join(log_directory, f"{args.slug}.log")
    if not recorded or not os.path.exists(log_path):
        print(f"unknown flow slug: {args.slug}")
        return 2
    with open(log_path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    for line in lines[max(len(lines) - args.tail, 0) :]:
        print(line)
    return 0
