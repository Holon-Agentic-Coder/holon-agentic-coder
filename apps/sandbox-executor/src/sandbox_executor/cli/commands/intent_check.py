from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from pathlib import Path

from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.git import run_git
from sandbox_executor.intent_prototype_reach import prototype_reach
from sandbox_executor.intent_scope_check import check_intent_scope, load_intent, render_text, to_json

ORDER = 11
_INVALID_INPUT_EXIT_CODE = 2


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "intent-check",
        help=(
            "Check a draft intent's scope without changing anything: report missing paths, propose companion files "
            "and warn about files no acceptance criterion names. Mark a file the intent creates with a trailing "
            "' (new)' or a leading 'new:'. Exits 1 when companions are proposed, 0 otherwise. Exits 2 when a scope "
            "entry is a directory or glob or the intent text names a control-plane path. With --prototype, also "
            "exits 2 when the diff does not apply at --base or reaches a module outside the scope (private names, "
            "type-checker workarounds, callers of a changed helper, or references through the old module to a name "
            "the change moves out of it)."
        ),
    )
    parser.add_argument("intent_file", help="Path to the draft intent JSON file (e.g. intents/my-task.json)")
    add_target_worktree_option(parser, default=None)
    parser.add_argument("--json", action="store_true", help="Print the report as JSON (missing, proposed, warnings).")
    parser.add_argument(
        "--prototype",
        metavar="DIFF",
        default=None,
        help="Path to a unified diff of the intended change ('-' reads standard input).",
    )
    parser.add_argument(
        "--base",
        metavar="COMMIT",
        default="HEAD",
        help="Commit the prototype diff applies to, read through git only (default: HEAD).",
    )
    parser.set_defaults(_run=run)


def _repository_root_of(path: str) -> str:
    if not os.path.isdir(path):
        raise ValueError(f"target worktree is not a directory: {path}")
    result = run_git(["rev-parse", "--show-toplevel"], cwd=path, check=False)
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else path


def _read_prototype(source: str) -> str:
    return sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")


def run(args: argparse.Namespace) -> int:
    try:
        worktree = _repository_root_of(args.target_worktree or os.getcwd())
        intent = load_intent(args.intent_file)
        report = check_intent_scope(intent, worktree)
        if args.prototype:
            reach = prototype_reach(worktree, args.base, _read_prototype(args.prototype), intent)
            report = dataclasses.replace(
                report,
                violations=[*report.violations, *reach.refusals],
                warnings=[*report.warnings, *reach.warnings],
            )
    except (ValueError, OSError, TimeoutError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return _INVALID_INPUT_EXIT_CODE
    print(json.dumps(to_json(report), indent=2) if args.json else render_text(report))
    if report.violations:
        return _INVALID_INPUT_EXIT_CODE
    return 1 if report.has_proposals else 0
