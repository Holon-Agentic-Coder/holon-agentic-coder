from __future__ import annotations

import argparse
import sys

from sandbox_executor.calibration_follow_up import (
    FollowUpRequest,
    FollowUpResult,
    calibrate_follow_up,
    default_seams,
)
from sandbox_executor.cli.commands._worktree_guard import DEFAULT_BRANCH_GUARD_HELP, default_branch_worktree_allowed
from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.launcher.messages import redact_cli_error

ORDER = 51


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "calibrate-follow-up",
        help=(
            "Land the calibration of an execution branch whose PR was merged before Stage 5 published it: run "
            "Stage 5, carry the report and missing ledger rows onto a <execution>/follow-up branch cut from the base, "
            "and open a new PR gated on its own CI and mergeability."
        ),
    )
    parser.add_argument("execution_branch", help="Merged execution branch name (e.g. I-.../P-.../E-.../_)")
    add_target_worktree_option(parser, default=".", help=DEFAULT_BRANCH_GUARD_HELP)
    parser.add_argument("--base", default="main", help="Branch the follow-up PR targets (default: main)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run Stage 5 and build the follow-up branch locally; push nothing and open no PR.",
    )
    parser.set_defaults(_run=run)


def _outcome_line(result: FollowUpResult) -> str:
    if result.nothing_to_land:
        return "nothing to land: the calibration is already on the base branch"
    if result.dry_run:
        return f"dry-run: would push {result.follow_up_branch} at {result.follow_up_sha}"
    return f"follow-up PR: {result.pr_url or f'#{result.pr_number}'}"


def summary_lines(result: FollowUpResult) -> list[str]:
    merged = result.merged_pr
    lines = [
        f"Calibration follow-up for merged PR #{merged.number if merged else '?'}",
        f"  merge commit: {merged.merge_sha if merged else '?'}",
        f"  stage 5 merged head: {result.merged_head or '?'}",
        f"  calibrated branch: {result.calibrated_branch}",
        f"  follow-up branch: {result.follow_up_branch}",
        f"  report: {result.report_path}",
        "  rows appended:" + ("" if result.rows_appended else " none"),
        *(f"    {path}: {count}" for path, count in sorted(result.rows_appended.items())),
    ]
    if result.refusal is None or result.pr_number is not None:
        lines.append(f"  {_outcome_line(result)}")
    if result.gate is not None:
        lines.append(f"  gate: {'passed' if result.gate.passed else 'not ready'} ({result.gate.describe()})")
    return lines


def run(args: argparse.Namespace) -> int:
    if not default_branch_worktree_allowed(args.target_worktree, "holon calibrate-follow-up"):
        return 1
    request = FollowUpRequest(args.execution_branch, args.target_worktree, args.base, bool(args.dry_run))
    try:
        result = calibrate_follow_up(request, default_seams(args.target_worktree))
    except (RuntimeError, OSError, ValueError) as error:
        print(f"Error during calibration follow-up: {redact_cli_error(error)}", file=sys.stderr)
        return 1
    if result.refusal:
        print(f"Error: {result.refusal}", file=sys.stderr)
    if result.merged_pr is not None:
        print("\n".join(summary_lines(result)))
    return result.exit_code
