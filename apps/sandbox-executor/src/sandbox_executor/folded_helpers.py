from __future__ import annotations

from collections.abc import Sequence

from sandbox_executor.review_ensemble_types import ReviewerResult, ReviewerVerdict


def _any_reviewer_objects(results: Sequence[ReviewerResult]) -> bool:
    flagged = [
        result
        for result in results
        if result.verdict is not ReviewerVerdict.APPROVED or result.counts.total or result.findings
    ]
    return bool(flagged)
