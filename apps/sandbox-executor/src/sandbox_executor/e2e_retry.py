from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

from sandbox_executor.e2e_failure_classes import _check_stage_results_succeeded, classify_attempt_failure
from sandbox_executor.e2e_guards import enforce_zero_pr_guard
from sandbox_executor.e2e_teardown import build_e2e_intent_prefix, teardown_e2e_intent
from sandbox_executor.e2e_types import (
    DEFAULT_E2E_MAX_ATTEMPTS,
    MAX_E2E_ATTEMPTS_CAP,
    E2EAttemptOutcome,
    E2EMachineryError,
    E2EModelOutputError,
    E2ERunOutcome,
    FailureCategory,
    GhRunnerCallable,
    TeardownReport,
    ZeroPRCheckResult,
    ZeroPRGuardViolationError,
)
from sandbox_executor.git import GitRunnerCallable, run_git

logger = logging.getLogger(__name__)

_RETRY_ALLOWED_OPTION_KEYS = frozenset(
    {
        "disposable_worktree",
        "worktree_branch",
        "worktree_resolver",
        "gh_runner",
        "git_runner",
    }
)


def _validate_max_attempts(max_attempts: int) -> int:
    valid_int = not isinstance(max_attempts, bool) and isinstance(max_attempts, int)
    if not valid_int or not (1 <= max_attempts <= MAX_E2E_ATTEMPTS_CAP):
        raise E2EMachineryError(
            f"max_attempts must be an integer between 1 and {MAX_E2E_ATTEMPTS_CAP}, got {max_attempts!r}."
        )
    return max_attempts


def _extract_attempt_worktree_info(
    attempt_result: Mapping[str, Any] | None,
    default_worktree: str | None,
    default_worktree_branch: str | None,
) -> tuple[str | None, str | None, dict[str, Any]]:
    if not isinstance(attempt_result, Mapping):
        return default_worktree, default_worktree_branch, {}
    disposable_worktree = attempt_result.get("disposable_worktree") or default_worktree
    worktree_branch = attempt_result.get("worktree_branch") or default_worktree_branch
    stages = attempt_result.get("stage_results")
    stage_dict = dict(stages) if isinstance(stages, Mapping) else dict(attempt_result)
    return disposable_worktree, worktree_branch, stage_dict


def _should_override_attempt_error(attempt_exc: BaseException | None, guard_exc: BaseException) -> bool:
    if attempt_exc is None or isinstance(guard_exc, ZeroPRGuardViolationError):
        return True
    return isinstance(guard_exc, E2EMachineryError) and not isinstance(attempt_exc, E2EMachineryError)


def _execute_guarded_attempt(
    attempt: int,
    intent_prefix: str,
    attempt_fn: Callable[[int, str], Mapping[str, Any] | None],
    repo_dir: str,
    options: Mapping[str, Any],
) -> tuple[E2EAttemptOutcome, BaseException | None]:
    disposable_worktree: str | None = options.get("disposable_worktree")
    worktree_branch: str | None = options.get("worktree_branch")
    worktree_resolver: Callable[[int, str], tuple[str | None, str | None]] | None = options.get("worktree_resolver")
    if worktree_resolver is not None:
        resolved_worktree, resolved_branch = worktree_resolver(attempt, intent_prefix)
        disposable_worktree = resolved_worktree or disposable_worktree
        worktree_branch = resolved_branch or worktree_branch
    gh_runner: GhRunnerCallable | None = options.get("gh_runner")
    git_runner: GitRunnerCallable = options.get("git_runner") or run_git
    stage_results: dict[str, Any] = {}
    attempt_exc: BaseException | None = None
    zero_pr_result: ZeroPRCheckResult | None = None

    try:
        try:
            raw_outcome = attempt_fn(attempt, intent_prefix)
            disposable_worktree, worktree_branch, stage_results = _extract_attempt_worktree_info(
                raw_outcome, disposable_worktree, worktree_branch
            )
            _check_stage_results_succeeded(stage_results)
        except BaseException as exc:
            logger.warning("end-to-end attempt failed (%s)", type(exc).__name__)
            attempt_exc = exc
        finally:
            try:
                zero_pr_result = enforce_zero_pr_guard(
                    repo_dir, intent_prefix, worktree_branch=worktree_branch, gh_runner=gh_runner
                )
            except BaseException as guard_exc:
                if _should_override_attempt_error(attempt_exc, guard_exc):
                    attempt_exc = guard_exc
    finally:
        teardown_report = teardown_e2e_intent(
            repo_dir,
            intent_prefix,
            disposable_worktree=disposable_worktree,
            worktree_branch=worktree_branch,
            git_runner=git_runner,
        )

    if attempt_exc is None:
        return (
            E2EAttemptOutcome(
                attempt=attempt,
                intent_prefix=intent_prefix,
                succeeded=True,
                stage_results=stage_results,
                teardown_report=teardown_report,
                zero_pr_result=zero_pr_result,
            ),
            None,
        )
    category = classify_attempt_failure(attempt_exc, stage_results)
    return (
        E2EAttemptOutcome(
            attempt=attempt,
            intent_prefix=intent_prefix,
            succeeded=False,
            stage_results=stage_results,
            teardown_report=teardown_report,
            zero_pr_result=zero_pr_result,
            failure_category=category,
            error_message=str(attempt_exc),
        ),
        attempt_exc,
    )


def run_e2e_with_retry(
    attempt_fn: Callable[[int, str], Mapping[str, Any] | None],
    *,
    repo_dir: str,
    base_slug: str = "e2e-flow",
    max_attempts: int = DEFAULT_E2E_MAX_ATTEMPTS,
    **kwargs: Any,
) -> E2ERunOutcome:
    epoch_fn: Callable[[], int] | None = kwargs.pop("epoch_fn", None)
    extra_keys = set(kwargs) - _RETRY_ALLOWED_OPTION_KEYS
    if extra_keys:
        raise TypeError(f"run_e2e_with_retry() got unexpected keyword argument(s): {', '.join(sorted(extra_keys))}")

    validated_max = _validate_max_attempts(max_attempts)
    teardown_reports: list[TeardownReport] = []
    zero_pr_results: list[ZeroPRCheckResult] = []
    attempt_outcomes: list[E2EAttemptOutcome] = []
    base_epoch = int(time.time()) if epoch_fn is None else int(epoch_fn())
    last_error: BaseException | None = None

    for attempt in range(1, validated_max + 1):
        epoch = (base_epoch + attempt - 1) if epoch_fn is None else int(epoch_fn())
        attempt_slug = base_slug if attempt == 1 else f"{base_slug}-{attempt}"
        intent_prefix = build_e2e_intent_prefix(attempt_slug, epoch=epoch)
        outcome, attempt_exc = _execute_guarded_attempt(attempt, intent_prefix, attempt_fn, repo_dir, kwargs)
        if outcome.teardown_report is not None:
            teardown_reports.append(outcome.teardown_report)
        if outcome.zero_pr_result is not None:
            zero_pr_results.append(outcome.zero_pr_result)
        attempt_outcomes.append(outcome)

        if outcome.succeeded:
            return E2ERunOutcome(
                succeeded=True,
                attempts_run=attempt,
                intent_prefix=intent_prefix,
                stage_results=outcome.stage_results,
                teardown_reports=tuple(teardown_reports),
                zero_pr_results=tuple(zero_pr_results),
                attempts=tuple(attempt_outcomes),
            )

        last_error = attempt_exc
        if attempt_exc is not None and not isinstance(attempt_exc, Exception):
            raise attempt_exc
        if outcome.failure_category == FailureCategory.MACHINERY:
            if isinstance(attempt_exc, E2EMachineryError):
                raise attempt_exc
            raise E2EMachineryError(
                f"Non-retryable E2E machinery failure on attempt {attempt}: {attempt_exc}"
            ) from attempt_exc

    error_message = f"E2E model-output failure persisted after {validated_max} attempt(s): {last_error}"
    if isinstance(last_error, E2EModelOutputError):
        raise E2EModelOutputError(error_message) from last_error
    raise E2EModelOutputError(error_message)
