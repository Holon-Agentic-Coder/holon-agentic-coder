#!/usr/bin/env python3
import argparse
import contextlib
import functools
import json
import logging
import os
import sys
from collections.abc import Callable
from typing import Any

from sandbox_executor.agent_runner import get_workspace_dir
from sandbox_executor.entrypoint import acceptance_check
from sandbox_executor.entrypoint import review_loop_commit as _commit
from sandbox_executor.entrypoint import review_loop_prepare as _prepare
from sandbox_executor.entrypoint import review_loop_prompt as _prompt
from sandbox_executor.entrypoint import review_loop_resolver as _resolver
from sandbox_executor.entrypoint import review_loop_verify as _verify
from sandbox_executor.entrypoint.rejected_attempt import previous_failure_section
from sandbox_executor.entrypoint.review_loop_args import build_parser, require_agent_and_model
from sandbox_executor.entrypoint.review_loop_commit import (
    CommitCallbacks,
    CommitOptions,
    _bounded_error_context,
    _intent_row,
)
from sandbox_executor.entrypoint.review_loop_conflicts import _check_conflicts_or_leave_to_host
from sandbox_executor.entrypoint.review_loop_prompt import (
    _build_resolver_prompt,
    _load_resolver_findings,
    _load_resolver_touch_set,
    deserialize_finding_dispositions,
)
from sandbox_executor.entrypoint.review_loop_resolver import (
    _build_resolver_outcome,
    _resolver_no_fallback,
    _ResolverRunOutcome,
    _ResolverStepDownTarget,
    _ResolverTurnAttempt,
    _run_resolver_with_step_down,
)
from sandbox_executor.entrypoint.review_loop_test_repair import CommitAnswer, TestRepair
from sandbox_executor.entrypoint.review_markdown_gate import run_markdown_gate
from sandbox_executor.entrypoint.targeted_test_mode import ReviewTestRun
from sandbox_executor.entrypoint.uv_lock import check_lockfile
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.delta_review_forwarding import load_forwarded_decision
from sandbox_executor.flow.review.loop import run_review_loop
from sandbox_executor.flow.review.verdict import review_loop_approved, review_summary_lines
from sandbox_executor.flow.stage_conflicts import _PredictedCodeConflictError, check_and_resolve_stage_conflicts
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.module_budget_guard import with_module_budget_flag
from sandbox_executor.plan_artifact_format import format_own_plan_artifacts
from sandbox_executor.plan_paths import is_row_of_plan, plan_branch_of
from sandbox_executor.quota_park import QuotaStop
from sandbox_executor.ref_names import INTENT_SUFFIX
from sandbox_executor.worktree_head import head_guard

logger = logging.getLogger("holon.entrypoint.review_loop")

_FORBIDDEN_GIT_FLAGS = _commit._FORBIDDEN_GIT_FLAGS
_SEVERITY_ORDER = _commit._SEVERITY_ORDER
_assert_safe_git_args = _commit._assert_safe_git_args
_resolver_commit_message = _commit._resolver_commit_message
_read_json_payload = _prompt._read_json_payload
_parse_positive_int = _prompt._parse_positive_int
_parse_reviewers = _prompt._parse_reviewers
_parse_finding_row = _prompt._parse_finding_row
_parse_touch_set = _prompt._parse_touch_set
_touch_set_prompt_section = _prompt._touch_set_prompt_section
_RESOLVER_PATHSPEC = _commit._RESOLVER_PATHSPEC
run_cmd = _prepare.run_cmd
_checked = _prepare._checked
_write_json_result_file = _prepare._write_json_result_file
_run_resolver_agent = _resolver._run_resolver_agent
# why: the commit step calls the verification with two fixed arguments, so one resolver run's test record lives here.
_RESOLVER_TESTS = ReviewTestRun()


def _load_delta_request(context: FlowContext, repo_dir: str, rel_path: str | None) -> None:
    if rel_path and not load_forwarded_decision(context, repo_dir, rel_path):
        print(f"Ignoring --delta-request={rel_path}: not a valid scoped decision; reviewing in full.", file=sys.stderr)


def _verify_before_push(repo_dir: str, iteration: int | None = None) -> tuple[bool, bool, str | None]:
    # why: the callbacks resolve this module's globals per call, so a monkeypatched run_cmd still applies
    callbacks = _verify.VerifyCallbacks(
        run_cmd=run_cmd,
        check_lockfile=check_lockfile,
        run_markdown_gate=run_markdown_gate,
    )
    return _verify._verify_before_push(repo_dir, iteration, callbacks=callbacks, test_run=_RESOLVER_TESTS)


def _with_commit_callbacks[T](fn: Callable[..., T]) -> Callable[..., T]:
    # why: the callbacks resolve this module's globals per call, so a monkeypatched run_cmd or hook still applies
    @functools.wraps(fn)
    def bound(*args: Any, **kwargs: Any) -> T:
        callbacks = CommitCallbacks(
            run_cmd=run_cmd,
            verify_before_push=_verify_before_push,
            checked=lambda args, repo_dir, stage: _prepare._checked(args, repo_dir, stage, run_cmd_fn=run_cmd),
            format_own_plan_artifacts=format_own_plan_artifacts,
            restore_budget_config=_restore_budget_config,
            log_stderr=lambda message: print(message, file=sys.stderr),
        )
        return fn(*args, callbacks=callbacks, **kwargs)

    return bound


_worktree_changed_paths = _with_commit_callbacks(_commit._worktree_changed_paths)
_touch_set_commit_refusal = _with_commit_callbacks(_commit._touch_set_commit_refusal)
_reset_to_pre_resolver_head = _with_commit_callbacks(_commit._reset_to_pre_resolver_head)
_stage_and_commit_resolution = _with_commit_callbacks(_commit._stage_and_commit_resolution)
_restore_budget_config = _with_commit_callbacks(_commit._restore_budget_config)
_commit_resolution = _with_commit_callbacks(_commit._commit_resolution)


_PLANS_LEDGER_REL = "holon-knowledge/ledger/plans.jsonl"


def _execute_resolver_turn(
    repo_dir: str,
    head_branch: str,
    iteration: int,
    prompt: str,
    agent_model: tuple[str, str],
) -> _ResolverTurnAttempt:
    dispositions_path = os.path.join(repo_dir, ".holon", "review", f"iter-{iteration}", "dispositions.json")
    agent_name, model_name = agent_model
    label = f"resolver turn (iteration {iteration})"
    error: str | None = None
    output_tail = ""
    quota_stop: QuotaStop | None = None
    raw_dispositions: list[dict[str, Any]] = []
    try:
        with head_guard(
            repo_dir,
            head_branch,
            label,
            lambda message: print(message, file=sys.stderr),
            run=lambda args, cwd=None, check=False, **_: run_cmd(["git", *args], cwd=cwd, check=check),
        ) as guard:
            raw_dispositions = _run_resolver_agent(repo_dir, agent_name, model_name, prompt, dispositions_path)
    except Exception as exc:
        error = f"Resolver turn failed: {_bounded_error_context(str(exc))}"
        output_tail = getattr(exc, "output_tail", "")
        quota_stop = getattr(exc, "quota_stop", None)
    finally:
        if os.path.exists(dispositions_path):
            with contextlib.suppress(OSError):
                os.remove(dispositions_path)
    if error is None and guard.refused and guard.outcome:  # why: a commit off the branch would never be pushed
        error = f"Resolver turn moved HEAD off '{head_branch}': {guard.outcome.message}"
    return _ResolverTurnAttempt(raw_dispositions, error, output_tail, quota_stop)


def _run_resolver_mode(
    args: argparse.Namespace,
    repo_dir: str,
    head_branch: str,
    agent_name: str,
    model_name: str,
) -> None:
    findings_source = args.findings_file or args.result_file
    findings, action_ids = _load_resolver_findings(findings_source)
    touch_set = _load_resolver_touch_set(findings_source)
    dispositions_path = os.path.join(repo_dir, ".holon", "review", f"iter-{args.iteration}", "dispositions.json")
    pre_resolver_head = ""
    error: str | None = None
    try:
        pre_resolver_head = (_checked(["git", "rev-parse", "HEAD"], repo_dir, "resolve").stdout or "").strip()
    except _prepare.ReviewPreparationError as exc:
        error = f"Resolver HEAD read failed: {_bounded_error_context(str(exc))}"
    intent_data = _intent_row(repo_dir, head_branch)
    with_module_budget_flag(os.environ, intent_data)

    raw_dispositions: list[dict[str, Any]] = []
    output_tail = ""
    # why: a namespace built without the review flag stays in full mode; only an exact True turns the targeted mode on.
    targeted = getattr(args, "targeted_review_tests", False) is True
    target = _ResolverStepDownTarget(
        agent=agent_name,
        model=model_name,
        execute_turn=_execute_resolver_turn,
        no_fallback=_resolver_no_fallback(findings_source),
    )
    take_turn = functools.partial(_run_resolver_with_step_down, repo_dir, head_branch, args.iteration, target=target)
    repair = TestRepair(repo_dir, args.iteration, take_turn, _RESOLVER_TESTS)
    if error is None and findings and not args.dry_run:
        prompt = _build_resolver_prompt(
            repo_dir,
            head_branch,
            args.iteration,
            findings,
            dispositions_path,
            touch_set=touch_set,
            **({"targeted_tests": True} if targeted else {}),
        ) + previous_failure_section(repo_dir, pre_resolver_head)
        attempt = repair.first_turn(prompt)
        raw_dispositions, error, output_tail = attempt.raw_dispositions, attempt.error, attempt.output_tail

    dispositions = deserialize_finding_dispositions(raw_dispositions, findings, action_ids)
    head_sha, lint_ok, tests_ok = pre_resolver_head, False, False
    try:
        with _RESOLVER_TESTS.scoped(targeted, (row.path for row in findings)):
            if error is None and findings:
                options = CommitOptions(
                    dry_run=args.dry_run,
                    pre_resolver_head=pre_resolver_head,
                    intent_data=intent_data,
                    touch_set=touch_set,
                )

                def commit(raw: list[dict[str, Any]]) -> CommitAnswer:
                    answers = deserialize_finding_dispositions(raw, findings, action_ids)
                    return _commit_resolution(repo_dir, head_branch, args.iteration, answers, options)

                dispositions, head_sha, lint_ok, tests_ok, error = repair.commit_repaired(raw_dispositions, commit)
    except Exception as exc:
        # why: whatever escapes verification or commit, the host still gets a result with the error preserved
        error = f"Resolver verification or commit failed: {_bounded_error_context(str(exc))}"

    result = _ResolverRunOutcome(
        dispositions,
        head_sha,
        lint_ok,
        tests_ok,
        error,
        output_tail,
        quota_park=repair.quota_park,
        model_step_downs=tuple(repair.step_downs),
        test_fields=_RESOLVER_TESTS.outcome_fields(),
    )
    outcome = _build_resolver_outcome(args, head_branch, repo_dir, findings, result)
    _write_json_result_file(args.result_file, outcome)
    if args.json:
        print(json.dumps(outcome, indent=2))
    sys.exit(outcome["exit_code"])


def _resolve_plan_branch(repo_dir: str, head_branch: str) -> str | None:
    try:
        # why: keyed on the intent and plan id together, never the plan id alone
        if any(is_row_of_plan(d, head_branch) for d in read_merged_rows(os.path.join(repo_dir, _PLANS_LEDGER_REL))):
            return plan_branch_of(head_branch) + INTENT_SUFFIX
    except Exception as exc:
        logger.debug("Non-fatal error reading plans ledger: %s", exc)
    return None


def _build_review_context(
    args: argparse.Namespace, repo_dir: str, head_branch: str, agent_name: str, model_name: str
) -> FlowContext:
    intent_data = _intent_row(repo_dir, head_branch)
    with_module_budget_flag(os.environ, intent_data)
    review_scope_paths = [p.strip() for raw in (args.review_paths or []) for p in raw.split(",") if p.strip()]
    context = FlowContext(
        target_worktree=repo_dir,
        intent_data=intent_data,
        plan_branch=_resolve_plan_branch(repo_dir, head_branch),
        execution_branch=head_branch,
        agent=agent_name,
        model=model_name,
        dry_run=args.dry_run,
        skip_push=args.skip_push,
        max_review_iterations=args.max_iterations,
        token_reduce=args.token_reduce or args.mitm_web,
        mitm_web=args.mitm_web,
        review_scope_paths=review_scope_paths,
        targeted_review_tests=args.targeted_review_tests,
    )
    _load_delta_request(context, repo_dir, args.delta_request)
    return context


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.iteration < 1:
        parser.error(f"--iteration must be at least 1, got {args.iteration}.")
    if args.reviewer_concurrency < 1:
        parser.error(f"--reviewer-concurrency must be at least 1, got {args.reviewer_concurrency}.")

    # why: the host CLI always passes resolved values, so there is no harness detection inside the container
    agent_name, model_name = require_agent_and_model(parser, args)
    repo_dir = args.target_worktree or get_workspace_dir()
    os.makedirs(repo_dir, exist_ok=True)

    # why: fail closed before any consensus is computed
    try:
        review = _prepare._prepare_workspace(repo_dir, args.target, run_cmd_fn=run_cmd)
    except _prepare.ReviewPreparationError as exc:
        _prepare._fail_preparation(repo_dir, args.target, exc, args.json, result_file=args.result_file)
        return
    # why: a PR stays the loop target so mergeability, CI and posting address the PR; ledger lookups use its head branch
    loop_target = review.raw if review.is_pr else review.head_branch
    head_branch = review.head_branch

    check_conflicts = functools.partial(
        check_and_resolve_stage_conflicts, repo_dir=repo_dir, target_branch="main", stage_name="review"
    )
    _check_conflicts_or_leave_to_host(check_conflicts, _PredictedCodeConflictError, args.result_file)
    if args.resolve:
        _run_resolver_mode(args, repo_dir, head_branch, agent_name, model_name)
        return
    if args.acceptance_check:
        sys.exit(acceptance_check.run(args, repo_dir, agent_name, model_name, head_branch))

    context = _build_review_context(args, repo_dir, head_branch, agent_name, model_name)
    # why: a reviewer turn runs in the mounted worktree and may leave HEAD off the branch
    with head_guard(
        repo_dir,
        head_branch,
        f"reviewer ensemble (iteration {args.iteration})",
        lambda message: print(message, file=sys.stderr),
        lambda args, cwd=None, check=False, **_: run_cmd(["git", *args], cwd=cwd, check=check),
    ):
        loop_res = run_review_loop(
            context=context,
            target=loop_target,
            max_iterations=args.max_iterations,
            ensemble_size=args.ensemble_size,
            auto_pr=args.auto_pr,
            dry_run=args.dry_run,
            skip_post=args.skip_post,
            defer_ci_settle=args.skip_post,
            first_iteration=args.iteration,
            ledger_file=_prepare._SCRATCH_LEDGER if args.result_file else None,
            reviewer_concurrency=args.reviewer_concurrency,
        )

    _prepare._write_json_result_file(args.result_file, loop_res)
    # why: exit 0 only for an APPROVED ensemble verdict whose consensus was approved and posted
    approved = review_loop_approved(loop_res)
    if args.json:
        print(json.dumps(loop_res, indent=2))
    else:
        _prepare._print_review_summary(
            args.target, args.max_iterations, loop_res, approved, review_summary_lines(loop_res)
        )
    sys.exit(0 if approved else 1)


if __name__ == "__main__":
    main()
