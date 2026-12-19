from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path

from sandbox_executor import local_llm
from sandbox_executor.agent_defaults import (
    MissingAgentRunnerError,
    MissingModelError,
    UnmappedAgentRunnerError,
    normalise_agent_id,
    resolve_agent_runner,
    resolve_model,
)
from sandbox_executor.cli.options import add_runner_options
from sandbox_executor.launcher.messages import redact_cli_error
from sandbox_executor.orchestration import StaticLaunchReport, issue_coverage, run_static_launch_check

ORDER = 70


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "launch-check",
        help="Validate an intent file deterministically with zero LLM calls (schema, scope AST sanity, "
        "line-budget headroom, and open-PR file overlap).",
    )
    parser.add_argument("intent_file", help="Path to the intent JSON file to validate.")
    parser.add_argument(
        "--target-worktree",
        default=None,
        help="Repository root the intent scope resolves against (default: current directory).",
    )
    parser.add_argument("--json", action="store_true", help="Emit the launch report as JSON.")
    parser.add_argument(
        "--issue",
        default=None,
        metavar="REF",
        help="GitHub issue <owner>/<repo>#<N> or #<N> whose acceptance items must be covered; use together with "
        "--coverage. No LLM is called.",
    )
    parser.add_argument(
        "--coverage",
        default=None,
        metavar="RECORD",
        help="Coverage record JSON mapping each acceptance item to its criterion, with excluded reasons, full_suite "
        "and maintainer_instruction; use together with --issue. No LLM is called.",
    )
    parser.add_argument(
        "--full-suite",
        choices=("required", "deferred"),
        default="required",
        help="Whether --coverage must carry a passing full-suite run (default: required); deferred skips the passing "
        "full-suite run requirement and leaves it to Stage 3.",
    )
    add_runner_options(parser)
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


def _host_local_model_error(args: argparse.Namespace) -> str | None:
    if not local_llm.local_llm_requested():
        return None
    try:
        agent = resolve_agent_runner(getattr(args, "agent", None), log=False).value
    except (MissingAgentRunnerError, UnmappedAgentRunnerError):
        return None
    if normalise_agent_id(agent) != "pi":
        return None
    # why: the intent file names no runner, so host-local selection is checked against the CLI or env runner and model.
    try:
        resolve_model(agent, getattr(args, "model", None), log=False, validate=True)
    except MissingModelError as exc:
        return redact_cli_error(exc)
    return None


def _full_suite_deferred(args: argparse.Namespace) -> bool:
    return getattr(args, "full_suite", "required") == "deferred"


def _issue_coverage_errors(args: argparse.Namespace) -> list[str]:
    issue = getattr(args, "issue", None)
    if issue is None:
        return []
    coverage = getattr(args, "coverage", None)
    if coverage is None:
        return ["launch-check --issue needs --coverage <record>"]
    try:
        record = issue_coverage.load_coverage_record(Path(coverage))
        markdown = issue_coverage.fetch_issue_markdown(issue)
    except issue_coverage.CoverageRecordError as exc:
        return [str(exc)]
    return issue_coverage.issue_coverage_errors(markdown, record, defer_full_suite=_full_suite_deferred(args))


def _with_full_suite_deferral(report: StaticLaunchReport, args: argparse.Namespace) -> StaticLaunchReport:
    if getattr(args, "issue", None) is None or not _full_suite_deferred(args):
        return report
    return dataclasses.replace(report, warnings=(*report.warnings, issue_coverage.FULL_SUITE_DEFERRED))


def run(args: argparse.Namespace) -> int:
    report = run_static_launch_check(args.intent_file, _repo_root(args))
    if (local_error := _host_local_model_error(args)) is not None:
        report = dataclasses.replace(report, ok=False, errors=(*report.errors, local_error))
    if issue_errors := _issue_coverage_errors(args):
        report = dataclasses.replace(report, ok=False, errors=(*report.errors, *issue_errors))
    report = _with_full_suite_deferral(report, args)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        _print_human_report(report)
    return 0 if report.ok else 1
