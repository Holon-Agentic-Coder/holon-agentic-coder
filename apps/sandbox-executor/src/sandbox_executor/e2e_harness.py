from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.budgets import Budgets
from sandbox_executor.e2e_failure_classes import _check_stage_results_succeeded
from sandbox_executor.e2e_guards import (
    assert_no_skip_review_flag,
    enforce_zero_pr_guard,
    validate_e2e_local_llm_env,
)
from sandbox_executor.e2e_retry import run_e2e_with_retry
from sandbox_executor.e2e_teardown import (
    _intent_slug_from_prefix,
    assert_refs_within_intent_prefix,
    build_e2e_intent_prefix,
    is_ref_within_intent_prefix,
    normalise_ref_name,
    teardown_e2e_intent,
    validate_e2e_intent_prefix,
)
from sandbox_executor.e2e_types import (
    DEFAULT_E2E_MAX_ATTEMPTS,
    E2EAttemptOutcome,
    E2EError,
    E2EMachineryError,
    E2EModelOutputError,
    E2ERunOutcome,
    FailureCategory,
    GhRunnerCallable,
    PrefixScopingError,
    TeardownReport,
    ZeroPRCheckResult,
    ZeroPRGuardViolationError,
)
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.pipeline import PipelineEngine
from sandbox_executor.git import GitRunnerCallable, run_git
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

__all__ = [
    "DEFAULT_E2E_MAX_ATTEMPTS",
    "E2EAttemptOutcome",
    "E2EError",
    "E2EMachineryError",
    "E2EModelOutputError",
    "E2EPipelineEngine",
    "E2ERunOutcome",
    "FailureCategory",
    "GhRunnerCallable",
    "PrefixScopingError",
    "TeardownReport",
    "ZeroPRCheckResult",
    "ZeroPRGuardViolationError",
    "assert_no_skip_review_flag",
    "assert_refs_within_intent_prefix",
    "build_e2e_intent_prefix",
    "enforce_zero_pr_guard",
    "is_ref_within_intent_prefix",
    "normalise_ref_name",
    "run_e2e_flow_test",
    "teardown_e2e_intent",
    "validate_e2e_intent_prefix",
    "validate_e2e_local_llm_env",
]

_DEFAULT_E2E_AGENT = "pi-agent"
_DEFAULT_E2E_MODEL = "local-model"


class E2EPipelineEngine(PipelineEngine):
    def __init__(
        self,
        context: FlowContext,
        from_stage: FlowStage | str | None = None,
        checkpoint_path: str | None = None,
        budgets: Budgets | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        context.skip_calibrate = True
        context.auto_calibrate = False
        super().__init__(
            context,
            from_stage=from_stage,
            checkpoint_path=checkpoint_path,
            budgets=budgets,
            clock=clock,
        )

    def execute_stage(self, stage: FlowStage) -> StageResult:
        if stage == FlowStage.REVIEW:
            now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            if not self.context.execution_branch:
                error_message = "Cannot enter Review pre-PR boundary without an active execution_branch in FlowContext."
                self.context.log(error_message)
                return StageResult(
                    FlowStage.REVIEW, StageStatus.FAILED, start_time=now, end_time=now, error=error_message
                )
            self.context.log("Stage 4 (REVIEW): E2E harness halting at pre-PR boundary before GitHub PR creation.")
            result = StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.HALTED_FOR_HUMAN,
                start_time=now,
                end_time=now,
                payload={
                    "halted_for_human": True,
                    "stopped_before_pr": True,
                    "pr_created": False,
                    "execution_branch": self.context.execution_branch,
                },
            )
            self.context.stage_results[FlowStage.REVIEW.value] = result
            return result
        return super().execute_stage(stage)


def run_e2e_flow_test(
    repo_dir: str,
    *,
    base_slug: str = "e2e-flow-verify",
    max_attempts: int = DEFAULT_E2E_MAX_ATTEMPTS,
    dispatcher: Callable[..., int] | None = None,
    **kwargs: Any,
) -> E2ERunOutcome:
    cli_args: Sequence[str] = kwargs.pop("cli_args", ())
    options: Mapping[str, Any] | None = kwargs.pop("options", None)
    agent: str | None = kwargs.pop("agent", None)
    model: str | None = kwargs.pop("model", None)
    assertion_fn: Callable[[FlowContext, dict[str, StageResult]], None] | None = kwargs.pop("assertion_fn", None)
    gh_runner: GhRunnerCallable | None = kwargs.pop("gh_runner", None)
    git_runner: GitRunnerCallable = kwargs.pop("git_runner", run_git)
    if kwargs:
        raise TypeError(f"run_e2e_flow_test() got unexpected keyword argument(s): {', '.join(sorted(kwargs))}")

    assert_no_skip_review_flag(cli_args=cli_args, options=options)
    resolved_agent = agent or os.getenv("HOLON_AGENT", "").strip() or _DEFAULT_E2E_AGENT
    resolved_model = model or os.getenv("HOLON_MODEL", "").strip() or _DEFAULT_E2E_MODEL

    def _resolve_attempt_worktree(_attempt: int, intent_prefix: str) -> tuple[str, str]:
        worktree_branch = f"flow-{_intent_slug_from_prefix(intent_prefix)}"
        disposable_worktree = os.path.join(os.path.dirname(os.path.abspath(repo_dir)), worktree_branch)
        return disposable_worktree, worktree_branch

    def _run_single_attempt(_attempt: int, intent_prefix: str) -> Mapping[str, Any]:
        disposable_worktree, worktree_branch = _resolve_attempt_worktree(_attempt, intent_prefix)
        if not os.path.exists(disposable_worktree):
            add_result = git_runner(
                ["worktree", "add", "--no-track", "-b", worktree_branch, disposable_worktree, "main"],
                cwd=repo_dir,
                check=False,
            )
            if add_result.returncode != 0:
                raise E2EMachineryError(
                    f"Failed to provision disposable E2E worktree {disposable_worktree!r}: "
                    f"{(add_result.stderr or add_result.stdout).strip()}"
                )

        intent_data: dict[str, Any] = {
            **default_assumptions_fields(),
            "slug": _intent_slug_from_prefix(intent_prefix),
            "branch": intent_prefix,
            "target_branch": "main",
            "description": "Disposable E2E flow verification intent.",
            "goal": "Add a deterministic E2E verification helper and unit test.",
            "labels": ["e2e", "flow"],
        }
        flow_context = FlowContext(
            target_worktree=disposable_worktree,
            intent_data=intent_data,
            agent=resolved_agent,
            model=resolved_model,
            dry_run=False,
            token_reduce=False,
            skip_calibrate=True,
            auto_calibrate=False,
            dispatcher=dispatcher,
        )
        checkpoint_file = os.path.join(disposable_worktree, ".holon", "e2e_checkpoint.json")
        results = E2EPipelineEngine(flow_context, checkpoint_path=checkpoint_file).run()
        _check_stage_results_succeeded(results)
        review_result = results.get(FlowStage.REVIEW.value)
        if review_result is None or not review_result.payload.get("stopped_before_pr"):
            raise E2EMachineryError("E2EPipelineEngine did not stop at the Stage 4 pre-PR boundary.")
        if assertion_fn is not None:
            assertion_fn(flow_context, results)
        return {
            "disposable_worktree": disposable_worktree,
            "worktree_branch": worktree_branch,
            "stage_results": results,
        }

    return run_e2e_with_retry(
        _run_single_attempt,
        repo_dir=repo_dir,
        base_slug=base_slug,
        max_attempts=max_attempts,
        worktree_resolver=_resolve_attempt_worktree,
        gh_runner=gh_runner,
        git_runner=git_runner,
    )
