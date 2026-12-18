from __future__ import annotations

import argparse
import importlib
import json
import os
import pkgutil
import sys

from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.flow.ledger_in_flight_rows import InFlightLedgerRows, read_in_flight_ledger_rows
from sandbox_executor.ledger.fragments import iter_fragment_files
from sandbox_executor.ledger.sourced_rows import (
    format_sourced_rows_table,
    query_sourced_rows,
    sourced_rows_json,
    worktree_ledger_name,
)

ORDER = 90
_DEFAULT_LEDGER_RELATIVE_PATH = "holon-knowledge/ledger/executions.jsonl"
_LEDGER_SUBCOMMAND_PREFIX = "ledger_"
_IN_FLIGHT_OUTSIDE_WORKTREE_WARNING = (
    "--in-flight has no effect: in-flight rows exist only for the target worktree's own "
    "holon-knowledge/ledger/{intents,plans,executions}.jsonl; only canonical and pending rows are shown"
)


def _resolve_worktree_path(path: str, target_worktree: str) -> str:
    if os.path.isabs(path):
        return path
    return os.path.join(target_worktree, path)


def _register_ledger_subcommands(ledger_subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    package = __name__.rpartition(".")[0]
    names = sorted(
        info.name
        for info in pkgutil.iter_modules(importlib.import_module(package).__path__)
        if info.name.startswith(_LEDGER_SUBCOMMAND_PREFIX)
    )
    for name in names:
        register_subcommand = getattr(importlib.import_module(f"{package}.{name}"), "register_ledger_subcommand", None)
        if callable(register_subcommand):
            register_subcommand(ledger_subparsers)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    ledger_parser = subparsers.add_parser(
        "ledger",
        help="Query and inspect Holon ledgers.",
    )
    ledger_subparsers = ledger_parser.add_subparsers(
        dest="ledger_command",
        required=True,
    )
    query_parser = ledger_subparsers.add_parser(
        "query",
        help=(
            "Query action and summary records from execution ledger, its pending fragments and the other open flow "
            "pull requests; each row is labelled canonical, pending or in-flight, with the branch it was read from."
        ),
    )
    query_parser.add_argument(
        "--ledger-file",
        default=_DEFAULT_LEDGER_RELATIVE_PATH,
        help=(
            "Path to execution ledger JSONL file (default: holon-knowledge/ledger/executions.jsonl); a canonical "
            "ledger also reads its holon-knowledge/ledger/pending/<ledger>/*.jsonl fragments."
        ),
    )
    query_parser.add_argument(
        "--entry-type",
        choices=["action", "summary", "all"],
        default="all",
        help="Filter records by entry type (action, summary, or all; default: all).",
    )
    query_parser.add_argument(
        "--category",
        choices=["code", "doc", "config", "test", "build", "dependency"],
        default=None,
        help="Filter action records by category.",
    )
    query_parser.add_argument(
        "--labels",
        default=None,
        help="Filter records by comma-separated labels (matches if any label exists).",
    )
    query_parser.add_argument(
        "--target",
        default=None,
        help="Filter records by substring match on target or plan branch.",
    )
    query_parser.add_argument(
        "--outcome",
        choices=["success", "failure", "reverted", "blocked"],
        default=None,
        help="Filter records by outcome or status.",
    )
    query_parser.add_argument(
        "--origin",
        choices=["initial_implementation", "pr_review", "ci_fix", "calibration", "operator"],
        default=None,
        help="Filter records by action origin.",
    )
    query_parser.add_argument(
        "--review-severity",
        choices=["critical", "important", "nit"],
        default=None,
        help="Filter records by review severity.",
    )
    query_parser.add_argument(
        "--query",
        "-q",
        dest="query",
        default=None,
        help="Case-insensitive substring search across action descriptions, summaries, and error contexts.",
    )
    query_parser.add_argument(
        "--keyword",
        dest="keyword",
        default=None,
        help="Alias for --query.",
    )
    query_parser.add_argument(
        "--json",
        action="store_true",
        help=(
            "Output matching records in structured JSON format; each object also carries 'source' (canonical, "
            "pending or in-flight) and 'source_branch' (the branch the row was read from)."
        ),
    )
    query_parser.add_argument(
        "--in-flight",
        dest="in_flight",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Include the rows of the other open flow pull requests (included by default), except those of the "
            "checked-out branch's own root intent. They are found with 'gh pr list' and one 'gh pr diff' per such "
            "pull request, and read with 'git show' from already fetched refs; no ref is fetched or checked out, so "
            "run 'git fetch' first. --no-in-flight shows canonical and pending rows only and makes no gh call."
        ),
    )
    query_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of records to return.",
    )
    add_target_worktree_option(query_parser, default=".")
    _register_ledger_subcommands(ledger_subparsers)
    ledger_parser.set_defaults(_run=run)


def _in_flight_ledger_rows(args: argparse.Namespace, ledger_file: str) -> InFlightLedgerRows:
    ledger_name = worktree_ledger_name(ledger_file, args.target_worktree)
    if ledger_name is None:
        warnings = (_IN_FLIGHT_OUTSIDE_WORKTREE_WARNING,) if args.in_flight is True else ()
        return InFlightLedgerRows("", warnings=warnings)
    return read_in_flight_ledger_rows(args.target_worktree, ledger_name, discover=args.in_flight is not False)


def _run_query(args: argparse.Namespace) -> int:
    ledger_file = _resolve_worktree_path(args.ledger_file, args.target_worktree)

    if not os.path.exists(ledger_file) and not iter_fragment_files(ledger_file):
        print(f"Error: Ledger file '{ledger_file}' does not exist.", file=sys.stderr)
        return 1

    in_flight = _in_flight_ledger_rows(args, ledger_file)
    for warning in in_flight.warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    rows = query_sourced_rows(
        ledger_file,
        in_flight.current_branch,
        in_flight.rows_by_branch,
        entry_type=args.entry_type,
        category=args.category,
        labels=args.labels,
        target=args.target,
        outcome=args.outcome,
        origin=args.origin,
        review_severity=args.review_severity,
        query=args.query or args.keyword,
        limit=args.limit,
    )

    if args.json:
        print(json.dumps(sourced_rows_json(rows), indent=2))
    else:
        print(format_sourced_rows_table(rows))
    return 0


def run(args: argparse.Namespace) -> int:
    ledger_run = getattr(args, "_ledger_run", None)
    if callable(ledger_run):
        return ledger_run(args)
    if getattr(args, "ledger_command", None) == "query":
        return _run_query(args)
    return 0
