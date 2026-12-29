from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sandbox_executor import agent_capabilities, local_llm
from sandbox_executor.agent_defaults import (
    MissingAgentRunnerError,
    MissingModelError,
    UnmappedAgentRunnerError,
    resolve_agent_runner,
    resolve_model,
)
from sandbox_executor.cli.commands._issue_intent_cli import resolve_issue_intent, temporary_intent_file
from sandbox_executor.cli.commands._launch_check_gates import (
    BLOCKED,
    OK,
    STATIC_CHECK_GATES,
    LaunchGate,
    evaluate_launch_gates,
)
from sandbox_executor.cli.options import add_runner_options
from sandbox_executor.launcher.messages import redact_cli_error
from sandbox_executor.orchestration import StaticLaunchReport, issue_coverage, run_static_launch_check

ORDER = 70


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "launch-check",
        help="Validate an intent file deterministically with zero LLM calls (schema, scope AST sanity, "
        "line-budget headroom, open-PR file overlap, and the gates holon flow refuses or waits on).",
    )
    parser.add_argument(
        "intent_file",
        nargs="?",
        default=None,
        help="Path to the intent JSON file to validate (optional when --issue is given).",
    )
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
        help="GitHub issue <owner>/<repo>#<N>, <repo>#<N>, or #<N>. Without intent_file, derives and inspects the "
        "issue intent; with intent_file, checks acceptance-item coverage together with --coverage. No LLM is called.",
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
        help="Whether --coverage must carry a passing full-suite run (default: required); deferred excuses a record "
        "with no full_suite run and leaves the run to Stage 3. A record that declares full_suite as deferred is "
        "accepted with either value, and a recorded failing run is always refused.",
    )
    add_runner_options(parser)
    parser.set_defaults(_run=run)


def _repo_root(args: argparse.Namespace) -> Path:
    return Path(args.target_worktree) if args.target_worktree else Path.cwd()


def _print_human_report(report: StaticLaunchReport, gates: tuple[LaunchGate, ...]) -> None:
    verdict = "ok" if report.ok else "blocked"
    print(f"launch-check {report.intent_path}: {verdict}")
    for error in report.errors:
        print(f"  error: {error}")
    for warning in report.warnings:
        print(f"  warning: {warning}")
    for gate in gates:
        if gate.status != OK:
            print(f"  gate {gate.name}: {gate.status}: {gate.detail}")


def _read_intent(path: str) -> Mapping[str, Any] | None:
    try:
        intent = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return intent if isinstance(intent, dict) else None


def _invalid_input(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return 2


def _launch_gates(
    args: argparse.Namespace,
    static_report: StaticLaunchReport,
    intent: Mapping[str, Any] | None = None,
) -> tuple[LaunchGate, ...]:
    resolved_intent = intent if intent is not None else (_read_intent(args.intent_file) if args.intent_file else None)
    if resolved_intent is None:
        return ()
    return evaluate_launch_gates(resolved_intent, static_report, str(_repo_root(args)), getattr(args, "agent", None))


def _with_blocked_gates(report: StaticLaunchReport, gates: tuple[LaunchGate, ...]) -> StaticLaunchReport:
    blocked = [gate for gate in gates if gate.status == BLOCKED and gate.name not in STATIC_CHECK_GATES]
    if not blocked:
        return report
    gate_errors = tuple(f"gate {gate.name} blocked: {gate.detail}" for gate in blocked)
    return dataclasses.replace(report, ok=False, errors=(*report.errors, *gate_errors))


def _host_local_model_error(args: argparse.Namespace) -> str | None:
    if not local_llm.local_llm_requested():
        return None
    try:
        agent = resolve_agent_runner(getattr(args, "agent", None), log=False).value
    except (MissingAgentRunnerError, UnmappedAgentRunnerError):
        return None
    if not agent_capabilities.supports_local_llm(agent):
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


def _json_payload(report: StaticLaunchReport, gates: tuple[LaunchGate, ...]) -> dict[str, object]:
    # why: an unreadable intent yields no gates, and its payload keeps the exact pre-gate key list callers pin
    if not gates:
        return report.to_dict()
    return {**report.to_dict(), "gates": [gate.to_dict() for gate in gates]}


def _static_report_and_intent(
    args: argparse.Namespace,
    repo_root: Path,
) -> tuple[StaticLaunchReport, Mapping[str, Any] | None, bool]:
    if args.intent_file:
        static_report = run_static_launch_check(args.intent_file, repo_root)
        return static_report, _read_intent(args.intent_file), getattr(args, "issue", None) is not None
    resolved = resolve_issue_intent(args.issue, repo_root)
    with temporary_intent_file(resolved.intent) as temp_path:
        raw_report = run_static_launch_check(temp_path, repo_root)
    static_report = dataclasses.replace(raw_report, intent_path=resolved.qualified_ref)
    return static_report, resolved.intent, getattr(args, "coverage", None) is not None


def run(args: argparse.Namespace) -> int:
    if not getattr(args, "intent_file", None) and not getattr(args, "issue", None):
        return _invalid_input("provide an intent_file or --issue <ref>")
    try:
        static_report, intent, check_coverage = _static_report_and_intent(args, _repo_root(args))
    except (ValueError, OSError, TimeoutError) as exc:
        return _invalid_input(str(exc))
    report = static_report
    if (local_error := _host_local_model_error(args)) is not None:
        report = dataclasses.replace(report, ok=False, errors=(*report.errors, local_error))
    if check_coverage and (issue_errors := _issue_coverage_errors(args)):
        report = dataclasses.replace(report, ok=False, errors=(*report.errors, *issue_errors))
    if check_coverage:
        report = _with_full_suite_deferral(report, args)
    gates = _launch_gates(args, static_report, intent=intent)
    report = _with_blocked_gates(report, gates)
    if args.json:
        print(json.dumps(_json_payload(report, gates), indent=2))
    else:
        _print_human_report(report, gates)
    return 0 if report.ok else 1
