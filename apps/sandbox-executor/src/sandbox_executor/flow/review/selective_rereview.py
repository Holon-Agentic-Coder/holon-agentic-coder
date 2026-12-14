from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

from sandbox_executor.flow.review.records import ReviewerResult, ReviewerStatus, ReviewerVerdict

DEFAULT_SELECTIVE_DELTA_LINES = 60


@dataclass(frozen=True)
class SelectiveDeltaScope:
    delta_lines: int
    delta_paths: tuple[str, ...] = ()
    dissenting_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectiveRereviewPlan:
    selective: bool
    kept_reviewers: tuple[ReviewerResult, ...] = ()
    rerun_indices: tuple[int, ...] = ()
    reason: str = ""


def is_carriable_approval(result: ReviewerResult) -> bool:
    return (
        result.status is ReviewerStatus.COMPLETED
        and result.verdict is ReviewerVerdict.APPROVED
        and result.counts.total == 0
        and not result.findings
    )


def dissenting_finding_paths(prior_reviewers: Sequence[ReviewerResult]) -> tuple[str, ...]:
    dissenting = (reviewer for reviewer in prior_reviewers if not is_carriable_approval(reviewer))
    return tuple(sorted({finding.path for reviewer in dissenting for finding in reviewer.findings}))


def _full_pass(reason: str) -> SelectiveRereviewPlan:
    return SelectiveRereviewPlan(False, (), (), reason)


def _split_prior(prior_reviewers: Sequence[ReviewerResult]) -> tuple[tuple, tuple]:
    kept = tuple(reviewer for reviewer in prior_reviewers if is_carriable_approval(reviewer))
    dissenting = tuple(reviewer for reviewer in prior_reviewers if not is_carriable_approval(reviewer))
    return kept, dissenting


def _outside_dissenting_scope(scope: SelectiveDeltaScope) -> list[str]:
    scope_paths = set(scope.dissenting_paths)
    return sorted({path for path in scope.delta_paths if path not in scope_paths})


def _delta_overflow(scope: SelectiveDeltaScope, max_delta_lines: int) -> str | None:
    if scope.delta_lines <= 0:
        return "no resolver delta to re-review"
    if scope.delta_lines > max_delta_lines:
        return f"delta {scope.delta_lines} lines over the {max_delta_lines}-line selective limit"
    if not scope.delta_paths:
        return "the resolver delta names no files"
    return None


def _outside_scope_reason(scope: SelectiveDeltaScope) -> str | None:
    outside = _outside_dissenting_scope(scope)
    return f"delta touches files outside the dissenting findings: {', '.join(outside)}" if outside else None


def _fallback_reason(
    iteration: int, kept: tuple, dissenting: tuple, scope: SelectiveDeltaScope, max_delta_lines: int
) -> str | None:
    if iteration < 2:
        return f"iteration {iteration} always reviews the full ensemble"
    if not kept and not dissenting:
        return "no prior reviewers to carry forward"
    if not kept:
        return "every prior reviewer dissented"
    if not dissenting:
        return "every prior reviewer approved cleanly"
    return _delta_overflow(scope, max_delta_lines) or _outside_scope_reason(scope)


def decide_selective_rereview(
    iteration: int,
    prior_reviewers: Sequence[ReviewerResult],
    scope: SelectiveDeltaScope,
    *,
    max_delta_lines: int = DEFAULT_SELECTIVE_DELTA_LINES,
) -> SelectiveRereviewPlan:
    kept, dissenting = _split_prior(prior_reviewers)
    fallback = _fallback_reason(iteration, kept, dissenting, scope, max_delta_lines)
    if fallback:
        return _full_pass(fallback)
    return SelectiveRereviewPlan(
        True,
        kept,
        tuple(reviewer.index for reviewer in dissenting),
        f"carried forward {len(kept)} approved reviewer(s); re-ran {len(dissenting)} dissenting",
    )


def _take_rerun_result(slot: int, rerun_results: list[ReviewerResult]) -> ReviewerResult:
    # why: consensus fails closed, so a slot the re-run left without a verdict is FAILED rather than dropped.
    if rerun_results:
        return replace(rerun_results.pop(0), index=slot)
    return ReviewerResult.failed(slot, "unknown", "unknown", "", "selective re-review returned no fresh verdict")


def merge_selective_results(
    kept_reviewers: Sequence[ReviewerResult], fresh_results: Sequence[ReviewerResult], size: int
) -> list[ReviewerResult]:
    kept_by_slot = {reviewer.index: reviewer for reviewer in kept_reviewers}
    rerun_results = list(fresh_results)
    merged: list[ReviewerResult] = []
    for slot in range(1, size + 1):
        if slot in kept_by_slot:
            merged.append(kept_by_slot[slot])
        else:
            merged.append(_take_rerun_result(slot, rerun_results))
    return merged
