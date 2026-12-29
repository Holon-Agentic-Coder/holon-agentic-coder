from __future__ import annotations

import argparse
import functools
import logging
import sys

from sandbox_executor import cli, flow_authorisation
from sandbox_executor.cli.commands._flow_context import (
    _build_flow_context,
    _check_dry_run_and_preflight,
    _check_skip_push,
    _resolve_checkpoint_and_intent,
)
from sandbox_executor.cli.commands._flow_context import _update_flow_context as _update_flow_context
from sandbox_executor.cli.commands._flow_issue_coverage import refuse_uncovered_issue
from sandbox_executor.cli.commands._flow_launch_admission import refuse_overlapping_launch
from sandbox_executor.cli.commands._flow_launch_options import add_launch_gate_options
from sandbox_executor.cli.commands._flow_measurement_options import add_background_measurement_option
from sandbox_executor.cli.commands._flow_model_step_down import launch_model_step_down
from sandbox_executor.cli.commands._flow_registry_launch import leased_flow_record
from sandbox_executor.cli.commands._flow_report import _calibrated_head_line as _calibrated_head_line
from sandbox_executor.cli.commands._flow_report import _report_flow_summary
from sandbox_executor.cli.commands._flow_report import _report_review_outcome as _report_review_outcome
from sandbox_executor.cli.commands._flow_resume_guard import PrMergeStopped, pr_watch_scope
from sandbox_executor.cli.commands._flow_runner_image import refresh_stale_runner_image
from sandbox_executor.cli.commands._flow_target_guard import refuse_changed_target_branch
from sandbox_executor.cli.commands._flow_targeted_options import add_targeted_test_options
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.cli.commands._flow_worktree import (
    TARGET_WORKTREE_HELP,
    _extract_flow_slug,
    ensure_flow_worktree,
    redirect_default_branch_target,
)
from sandbox_executor.cli.commands._issue_intent_cli import report_issue_stage1_slug
from sandbox_executor.cli.options import (
    _AGENT_HELP,
    _MODEL_HELP,
    _SKIP_PREFLIGHT_HELP,
    _TOKEN_REDUCE_HELP,
    add_target_worktree_option,
)
from sandbox_executor.flow import FlowContext, FlowStage
from sandbox_executor.flow.github.pr_links import IssueReference, parse_issue_reference
from sandbox_executor.flow.limit_wait import limit_parked_exit_code
from sandbox_executor.flow.stage_status import _PIPELINE_STOP_STATUSES
from sandbox_executor.flow_limits import (
    DEFAULT_MAX_TRANSIENT_RETRIES,
    LIMIT_PARKED_EXIT_CODE,
    LIMIT_WAIT_MAX_SECONDS_ENV,
    FlowLimits,
    flow_limits_scope,
    limit_wait_max_seconds_from_env,
)
from sandbox_executor.orchestration.flow_lease import FlowLeaseRefused, flow_lease_scope
from sandbox_executor.review_convergence import DEFAULT_MAX_REVIEW_ITERATIONS
from sandbox_executor.review_ensemble import ENSEMBLE_SIZE_HELP

logger = logging.getLogger(__name__)

ORDER = 60

_RUN_ONLY = "Applies to this run only; a resume does not inherit it from the checkpoint."

_FROM_STAGE_CHOICES = [s.value for s in FlowStage if s != FlowStage.COMPLETED]


def _issue_reference(value: str) -> IssueReference:
    try:
        return parse_issue_reference(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "flow",
        help="Run the automated 5-stage Holon Flow lifecycle pipeline.",
    )
    parser.add_argument(
        "intent_file",
        nargs="?",
        default=None,
        help="Path to local intent JSON file (e.g. intents/my-task.json)",
    )
    parser.add_argument(
        "--from-stage",
        choices=_FROM_STAGE_CHOICES,
        default=None,
        help=(
            "Resume pipeline from a specific stage. Without --checkpoint, loads the intent's checkpoint "
            "(.holon/flow/checkpoint-<slug>.json) from the target worktree when it exists."
        ),
    )
    parser.add_argument(
        "--checkpoint",
        default=None,
        help=(
            "Optional path to a flow checkpoint file. A --from-stage resume without it uses the intent's checkpoint in "
            "the target worktree when it exists."
        ),
    )
    parser.add_argument(
        "--amend-intent",
        action="store_true",
        help=(
            "Amend the checkpointed intent with the intent file's user-authored fields on a --checkpoint resume: "
            "the engine commits and pushes one append-only amendment row to intents.jsonl on the intent branch and "
            "the execution branch (never on a dry run) and then updates the checkpoint's intent. A failed commit or "
            "push refuses the resume before any stage runs. An amendment of only scope, out_of_scope, reserved, "
            "required_files or scope_expansion keeps the resume stage; any other amendment rewinds the resume to "
            "the plan stage unless --from-stage plan or execute was passed. Requires --checkpoint and an intent "
            f"file; the immutable lineage fields slug and target_branch never change. {_RUN_ONLY}"
        ),
    )
    parser.add_argument(
        "--agent",
        default=None,
        help=(
            f"{_AGENT_HELP} On a resume it applies to every remaining stage and role (the Stage 4 "
            "reviewers and resolver and the Stage 5 evaluating agent) and is recorded in the checkpoint; "
            "without it the checkpoint's runner is kept."
        ),
    )
    parser.add_argument(
        "--model",
        default=None,
        help=(
            f"{_MODEL_HELP} On a resume it applies to every remaining stage and role (the Stage 4 "
            "reviewers and resolver and the Stage 5 evaluating agent) and is recorded in the checkpoint; "
            "without it the checkpoint's model is kept unless --agent switches the runner."
        ),
    )
    parser.add_argument("--skip-preflight", action="store_true", help=_SKIP_PREFLIGHT_HELP)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=f"Validate stages and branches without executing external agents or git commits. {_RUN_ONLY}",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output pipeline status and stage results in structured JSON format to stdout.",
    )
    add_target_worktree_option(parser, default=".", help=TARGET_WORKTREE_HELP)
    parser.add_argument(
        "--skip-push",
        action="store_true",
        help=(
            "Skip pushing git branches to remote origin. Only valid with --dry-run: the intent, plan and "
            "execute stages dispatch role agents that fetch from origin, the review stage reviews the origin "
            "execution branch and the calibrate stage pushes to origin, so any non-dry run, including a "
            f"--from-stage or --checkpoint resume, is rejected before any stage runs. {_RUN_ONLY}"
        ),
    )
    parser.add_argument(
        "--skip-calibrate",
        action="store_true",
        help=f"Skip Stage 5 (post-execution calibration report generation). {_RUN_ONLY}",
    )
    add_launch_gate_options(parser)
    add_targeted_test_options(parser, _RUN_ONLY)
    add_background_measurement_option(parser, _RUN_ONLY)
    parser.add_argument(
        "--issue",
        type=_issue_reference,
        metavar="ISSUE",
        default=None,
        help=(
            "Name the issue this flow implements as <repo>#<number>, <owner>/<repo>#<number> or #<number>; the pull "
            "request body ends with Closes <owner>/<repo>#<number>. The <repo>#<number> and #<number> forms take the "
            "owner from the target repository's origin remote. A resume keeps the checkpointed issue unless the flag "
            "is passed again."
        ),
    )
    parser.add_argument(
        "--coverage",
        default=None,
        metavar="RECORD",
        help=(
            "Coverage record JSON mapping each acceptance item of the --issue to its criterion, with excluded "
            "reasons, full_suite and maintainer_instruction; checked before a new launch, never on a resume. "
            "No LLM is called."
        ),
    )
    parser.add_argument(
        "--max-review-iterations",
        type=int,
        default=DEFAULT_MAX_REVIEW_ITERATIONS,
        help=(
            "Maximum autonomous review iterations in Stage 4 (must be >= 1, default: %(default)s); at the cap with "
            "reviewers still objecting, Stage 4 halts with a re-scope report."
        ),
    )
    parser.add_argument(
        "--ensemble-size",
        type=int,
        default=None,
        help=ENSEMBLE_SIZE_HELP,
    )
    parser.add_argument(
        "--no-fallback",
        action="store_true",
        help=(
            "Stop at the first quota failure instead of stepping down the model ladder, in every role including "
            "the Stage 4 review resolver. A quota stop whose named reset lies within "
            f"{LIMIT_WAIT_MAX_SECONDS_ENV} (default 3600) is still waited out and resumed on the same runner and "
            f"model; a later reset records the marker and exits with code {LIMIT_PARKED_EXIT_CODE}. {_RUN_ONLY}"
        ),
    )
    parser.add_argument(
        "--max-transient-retries",
        type=int,
        default=DEFAULT_MAX_TRANSIENT_RETRIES,
        help=(
            "Retries of a transient stage failure, a role container that failed to start and changed nothing "
            "(must be >= 0, default: %(default)s). At the cap the stage halts with a report naming the role, the "
            f"tries and the resume command. {_RUN_ONLY}"
        ),
    )
    parser.add_argument(
        "--lease-dir",
        default=None,
        metavar="PATH",
        help=(
            "Directory of the host-wide flow lease registry, which also records each running flow with its scope "
            "(default: ~/.holon/flow-leases)."
        ),
    )
    parser.add_argument(
        "--max-concurrent-flows",
        type=int,
        default=None,
        help="Most flows of this runtime at once on the host (default 8 hosted, 1 local); over the cap exits 1.",
    )
    parser.add_argument(
        "--token-reduce",
        action="store_true",
        help=_TOKEN_REDUCE_HELP,
    )
    parser.add_argument(
        "--mitm-web",
        action="store_true",
        help=(
            "Launch mitmweb dashboard on port 8081 (configurable via HOLON_MITM_WEB_PORT) "
            "for real-time traffic inspection. Automatically enables --token-reduce."
        ),
    )
    parser.set_defaults(_run=run)


def _validate_flow_args(args: argparse.Namespace) -> bool:
    if getattr(args, "max_review_iterations", None) is not None and args.max_review_iterations < 1:
        print("Error: --max-review-iterations must be at least 1.", file=sys.stderr)
        sys.exit(1)
        return False
    if getattr(args, "ensemble_size", None) is not None and args.ensemble_size < 1:
        print("Error: --ensemble-size must be at least 1.", file=sys.stderr)
        sys.exit(1)
        return False
    if _flow_limits(args).max_transient_retries < 0:
        print("Error: --max-transient-retries must be at least 0.", file=sys.stderr)
        sys.exit(1)
        return False
    if getattr(args, "max_concurrent_flows", None) is not None and args.max_concurrent_flows < 1:
        print("Error: --max-concurrent-flows must be at least 1.", file=sys.stderr)
        sys.exit(1)
        return False
    return True


def _authorise_gated_options(args: argparse.Namespace) -> bool:
    if flow_authorisation.authorise_flow_run(args):
        return True
    sys.exit(1)
    return False


def _flow_limits(args: argparse.Namespace) -> FlowLimits:
    return FlowLimits(
        no_fallback=bool(getattr(args, "no_fallback", False)),
        max_transient_retries=getattr(args, "max_transient_retries", DEFAULT_MAX_TRANSIENT_RETRIES),
        limit_wait_max_seconds=limit_wait_max_seconds_from_env(),
    )


def _flow_exit_code(context: FlowContext) -> int:
    results = context.stage_results.values()
    if (limit_parked := limit_parked_exit_code(results)) is not None:
        return limit_parked
    return 1 if any(res.status in _PIPELINE_STOP_STATUSES for res in results) else 0


def _run_pipeline_and_report(args: argparse.Namespace, context: FlowContext) -> int:
    try:
        with flow_limits_scope(_flow_limits(args)), pr_watch_scope(args, context):
            result_dict = cli.run_flow_pipeline(
                context=context,
                from_stage=args.from_stage,
                checkpoint_path=args.checkpoint,
            )
    except PrMergeStopped as stopped:
        message = str(stopped)
        logger.info("%s", message)
        if callable(getattr(context, "log", None)):
            context.log(message)
        print(message, file=sys.stderr)
        return 0
    pipeline_exit = _flow_exit_code(context)
    dry_run = bool(getattr(args, "dry_run", False) or context.dry_run)
    exit_code = pipeline_exit if dry_run else apply_terminal_gate(context, pipeline_exit, result_dict)
    report_issue_stage1_slug(args, context, result_dict)
    _report_flow_summary(context, result_dict, bool(args.json))
    return exit_code


def run(args: argparse.Namespace) -> int | None:
    try:
        if not (_validate_flow_args(args) and _authorise_gated_options(args)):
            return None

        refuse_changed_target_branch(args)
        context, intent_data, flow_agent, flow_model = _resolve_checkpoint_and_intent(args)
        resumed = context is not None
        refuse_uncovered_issue(args, context)
        _check_skip_push(args, context)
        ensure_flow_worktree(args, context, intent_data)
        refuse_overlapping_launch(args, context)
        refresh_stale_runner_image(args, context, flow_agent)
        with launch_model_step_down(args, flow_agent, flow_model) as step_down:
            _check_dry_run_and_preflight(args, context, flow_agent, flow_model)
        redirect_default_branch_target(args, context, intent_data)

        context = _build_flow_context(args, context, intent_data, flow_agent, step_down.model)
        step_down.write_lines_to(context)
        slug = _extract_flow_slug(args, context, intent_data)
        cap = getattr(args, "max_concurrent_flows", None)
        dry_run = bool(getattr(args, "dry_run", False))
        lease = functools.partial(flow_lease_scope, getattr(args, "lease_dir", None), slug, cap, dry_run=dry_run)
        with leased_flow_record(args, context, slug, resumed=resumed, lease=lease):
            sys.exit(_run_pipeline_and_report(args, context))
    except FlowLeaseRefused as refused:
        print(f"Error: {refused}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error during flow execution: {cli.redact_cli_error(e)}", file=sys.stderr)
        sys.exit(1)
    return None
