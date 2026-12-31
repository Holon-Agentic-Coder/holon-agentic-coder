from __future__ import annotations

from dataclasses import replace as _replace

from sandbox_executor.flow.github.stage5_test_failure import _whole_tree_tests
from sandbox_executor.flow.review.consolidated_verification import (
    _TARGETED_STEP,
    _ConsolidatedTreeVerdict,
)
from sandbox_executor.last_test_run import (
    KIND_CONSOLIDATED as _KIND_CONSOLIDATED,
)
from sandbox_executor.last_test_run import (
    suite_run_kind as _suite_run_kind,
)
from sandbox_executor.resolver_result import bounded_output_tail as _bounded_output_tail


def _is_lint_failure(verdict: _ConsolidatedTreeVerdict) -> bool:
    return not verdict.lint_passed and "lint" in (verdict.step or "").lower()


@_suite_run_kind(_KIND_CONSOLIDATED)
def _join_whole_tree_verdict(
    worktree: str,
    verdict: _ConsolidatedTreeVerdict,
    target_branch: str = "main",
) -> _ConsolidatedTreeVerdict:
    if _is_lint_failure(verdict):
        return verdict
    result = _whole_tree_tests.run_whole_tree_tests(worktree, target_ref=target_branch)
    if result.status == _whole_tree_tests.STATUS_ABSENT:
        return verdict
    combined_seconds = (verdict.test_seconds or 0.0) + result.seconds
    if not result.blocks_push:
        return _replace(verdict, test_seconds=combined_seconds)
    whole_detail = result.output or _whole_tree_tests.format_whole_tree_failure(result)
    if verdict.tests_passed:
        tail = _bounded_output_tail(whole_detail)
        step = _TARGETED_STEP if verdict.lint_passed else verdict.step
    else:
        joined = "\n".join(part for part in (verdict.output_tail, whole_detail) if part).strip()
        tail = _bounded_output_tail(joined)
        step = verdict.step or _TARGETED_STEP
    return _replace(
        verdict,
        tests_passed=False,
        step=step,
        output_tail=tail,
        test_mode=verdict.test_mode or "targeted",
        test_seconds=combined_seconds,
    )
