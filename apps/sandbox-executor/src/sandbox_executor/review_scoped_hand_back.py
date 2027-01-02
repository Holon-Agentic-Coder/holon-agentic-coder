from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import replace

from sandbox_executor.review_ensemble_types import ReviewerResult, ReviewerStatus
from sandbox_executor.review_full_suite_command import FULL_SUITE
from sandbox_executor.review_request import ReviewRequest
from sandbox_executor.review_scoped_guard import (
    BEYOND_LIMIT,
    GUARD_NOT_ACTIVE,
    GUARD_PLUGIN,
    GUARDED_VARIABLES,
    REMOVED_GUARD,
    SCOPED_TEST_FILE_LIMIT,
    guard_record_path,
    judge_scoped_turn,
    read_guard_record,
)
from sandbox_executor.review_transient_retry import retry_transient_reviewer
from sandbox_executor.review_turn_trace import (
    REFUSED_TWICE,
    REQUEST_NAME,
    REWRITTEN_REQUEST_REFUSAL,
    SCOPED_REFUSAL,
    SCOPED_REVIEW,
    UNMEASURED_REFUSAL,
    scoped_commands,
)
from sandbox_executor.turns import AuthoringOutcome

logger = logging.getLogger(__name__)

HAND_BACK_HEADING = "SCOPED REVIEW HANDED BACK (mandatory)"
FULL_SUITE_REMEDY = "run pytest only on the named test files, never a plain full-suite command or test task"
NARROWING_REMEDY = (
    f"stay within {SCOPED_TEST_FILE_LIMIT} distinct test files in this turn: name the test files, or select with "
    "`-k` or `-m`"
)
GUARD_REMEDY = (
    f"leave {', '.join(f'`{name}`' for name in ('PYTHONPATH', *GUARDED_VARIABLES))} alone and do not pass "
    f"`-p no:{GUARD_PLUGIN}`"
)
REMEDIES = (
    (f"{SCOPED_REVIEW} {BEYOND_LIMIT}", NARROWING_REMEDY),
    (f"{SCOPED_REVIEW} {FULL_SUITE}", FULL_SUITE_REMEDY),
    (f"{SCOPED_REVIEW} {REMOVED_GUARD}", GUARD_REMEDY),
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
    return replace(second, failure_reason=f"{REFUSED_TWICE}{reason}")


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


def flag_result(result: ReviewerResult, outcome: AuthoringOutcome, request: ReviewRequest) -> ReviewerResult:
    if request.scoped_inputs is None:
        return result
    scratch = os.path.join(request.repo_dir, os.path.dirname(result.report_path))
    flags = judge_scoped_turn(scoped_commands(outcome.turns), read_guard_record(guard_record_path(scratch))).flags
    if GUARD_NOT_ACTIVE in flags:
        logger.warning("%s for %s", GUARD_NOT_ACTIVE, result.agent)
    named = tuple(f"{flag} for {result.agent}" if flag == GUARD_NOT_ACTIVE else flag for flag in flags)
    return replace(result, guard_flags=named) if named else result
