from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace

from sandbox_executor.review_command_words import CANNOT_BE_JUDGED
from sandbox_executor.review_ensemble_types import ReviewerResult, ReviewerStatus
from sandbox_executor.review_full_suite_command import FULL_SUITE, PLAIN_FORM
from sandbox_executor.review_transient_retry import retry_transient_reviewer
from sandbox_executor.review_turn_trace import (
    REQUEST_NAME,
    REWRITTEN_REQUEST_REFUSAL,
    SCOPED_REFUSAL,
    SCOPED_REVIEW,
    UNMEASURED_REFUSAL,
)

logger = logging.getLogger(__name__)

HAND_BACK_HEADING = "SCOPED REVIEW HANDED BACK (mandatory)"
FULL_SUITE_REMEDY = f"run a test only in the plain form `{PLAIN_FORM}` on the named test files"
REMEDIES = (
    (f"{SCOPED_REVIEW} {FULL_SUITE}", FULL_SUITE_REMEDY),
    (f"{SCOPED_REVIEW} {CANNOT_BE_JUDGED}", "write every command out literally and run no script this turn wrote"),
    (UNMEASURED_REFUSAL, "run at least one tool call with a readable command"),
    (REWRITTEN_REQUEST_REFUSAL, f"leave the {REQUEST_NAME} file in your scratch directory alone"),
)


# why: a refused turn's report and outputs are discarded before the one rerun, so no refused result becomes evidence.
def retry_or_hand_back(
    run: Callable[..., ReviewerResult],
    first: ReviewerResult,
    discard_scratch: Callable[[], None],
    template_text: str,
) -> ReviewerResult:
    result = first if _is_scoped_refusal(first) else retry_transient_reviewer(run, first, discard_scratch)
    if not _is_scoped_refusal(result):
        return result
    logger.warning("Reviewer %d scoped review refused, handed back once: %s", result.index, result.failure_reason)
    discard_scratch()
    second = run(template_text=f"{template_text}\n\n{hand_back_note(str(result.failure_reason))}")
    if not _is_scoped_refusal(second):
        return second
    logger.warning("Reviewer %d scoped review refused again, turn rejected: %s", second.index, second.failure_reason)
    reason = str(second.failure_reason).removeprefix(f"{SCOPED_REFUSAL}, ").removeprefix(f"{SCOPED_REVIEW} ")
    return replace(second, failure_reason=f"{SCOPED_REFUSAL} twice: {reason}")


# why: an unrecognised scoped reason still gets the full-suite remedy, so a hand-back never comes without one.
def hand_back_note(reason: str) -> str:
    remedy = next((remedy for marker, remedy in REMEDIES if reason.startswith(marker)), FULL_SUITE_REMEDY)
    return (
        f"{HAND_BACK_HEADING}: your previous scoped review turn was refused and discarded ({reason}). Review again "
        f"and {remedy}; a second refusal rejects your turn."
    )


def _is_scoped_refusal(result: ReviewerResult) -> bool:
    reason = result.failure_reason or ""
    return result.status is ReviewerStatus.FAILED and reason.startswith(SCOPED_REVIEW)
