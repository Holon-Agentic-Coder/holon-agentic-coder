from __future__ import annotations

import functools
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    AcceptanceReplyFailure,
    CriterionVerdict,
    acceptance_record_reusable,
    criteria_verdicts,
    normalised_criterion,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.issue_criteria import asked_criteria, collect_issue_boxes, intent_criteria
from sandbox_executor.flow.review.approval_fingerprint import is_bookkeeping_only_move
from sandbox_executor.git_repository import GitCommandError, GitRepository

NO_RECORD_REASON = "no acceptance check verdict covers this head"
ACCEPTANCE_CHECK_RECORD_MISSING = "acceptance_check_record_missing"
ACCEPTANCE_CRITERIA_NOT_PARSED = "acceptance_criteria_not_parsed"
_NO_RECORD_CAUSE = "the review loop recorded no acceptance check"


@dataclass(frozen=True)
class RecordedVerdicts:
    by_criterion: Mapping[str, CriterionVerdict] = field(default_factory=dict)
    missing_cause: str | None = None


def asked_texts(context: FlowContext, issue_data: dict[str, Any], attested: Iterable[str]) -> list[str]:
    # why: the review loop reads the asked criteria the same way, so the record matches the issue at gate time
    boxes = asked_criteria(collect_issue_boxes(issue_data), intent_criteria(context), attested)
    return [str(box["text"]) for box in boxes]


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def review_acceptance_record(context: FlowContext) -> Any:
    review = context.stage_results.get("review")
    payload = _as_dict(review.payload if review is not None else None)
    return _as_dict(payload.get("consensus")).get(ACCEPTANCE_RECORD_KEY)


def _not_covering_cause(head_sha: str) -> str:
    return f"the acceptance check record does not cover head `{head_sha}` or the issue criteria changed after the check"


def recorded_verdicts(context: FlowContext, repo_dir: str, head_sha: str, asked: Sequence[str]) -> RecordedVerdicts:
    if not asked:
        return RecordedVerdicts()
    record = review_acceptance_record(context)
    if not isinstance(record, dict):
        return RecordedVerdicts(missing_cause=_NO_RECORD_CAUSE)
    covers = functools.partial(is_bookkeeping_only_move, repo_dir)
    if not acceptance_record_reusable(record, asked, head_sha, covers):
        return RecordedVerdicts(missing_cause=_not_covering_cause(head_sha))
    verdicts = criteria_verdicts(record["verdicts"], asked)
    if isinstance(verdicts, AcceptanceReplyFailure):
        return RecordedVerdicts(missing_cause=verdicts.cause)
    return RecordedVerdicts(by_criterion={normalised_criterion(v.criterion): v for v in verdicts})


def is_plain_repository_path(path: str) -> bool:
    if not path or path.startswith(("-", "/")) or "\\" in path:
        return False
    return ".." not in PurePosixPath(path).parts


def exists_at_head(repo_dir: str, head_sha: str, path: str) -> bool:
    if not head_sha or head_sha.startswith("-") or not is_plain_repository_path(path):
        return False
    try:
        listed = GitRepository(repo_dir).run(["cat-file", "-e", f"{head_sha}:{path}"], check=False)
    except (OSError, GitCommandError):
        return False
    return listed.returncode == 0
