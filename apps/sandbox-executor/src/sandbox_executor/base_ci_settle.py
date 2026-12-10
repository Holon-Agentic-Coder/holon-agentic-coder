from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

GREEN = "green"
FAILED = "failed"
CANCELLED = "cancelled"
PENDING = "pending"
UNREADABLE = "unreadable"
NO_CI_RECORDED = "no_ci_recorded"
NOT_GITHUB = "not_github"
MERGE_QUEUE_GREEN = "merge_queue_green"
QUEUED_ONLY = "queued_only"

VERDICT_BY_CHECKS_CLASS = {"passed": GREEN, "failed": FAILED, "cancelled": CANCELLED}
ALWAYS_PROCEEDS = frozenset({GREEN, NOT_GITHUB, NO_CI_RECORDED, MERGE_QUEUE_GREEN, QUEUED_ONLY})
REPAIR_EXEMPT = frozenset({FAILED, CANCELLED, PENDING})
GREEN_STARTING_VERDICTS = frozenset({GREEN, MERGE_QUEUE_GREEN})
PROCEED_REASONS = {
    NOT_GITHUB: "not a GitHub origin; no CI service to read",
    NO_CI_RECORDED: "no CI recorded on base head",
    MERGE_QUEUE_GREEN: "its merge-queue checks all passed; push re-run still pending",
    QUEUED_ONLY: "only checks still waiting for a runner remain",
}

_MERGE_GROUP_EVENT = "merge_group"
_RUNNERLESS_STATUS = "queued"
_PASSED_CLASS = "passed"

HeadCheck = dict[str, Any]
ChecksClassifier = Callable[[list[HeadCheck]], str]
CheckPredicate = Callable[[Mapping[str, Any]], bool]


def proceeds(verdict: str, exempt: bool) -> bool:
    return verdict in ALWAYS_PROCEEDS or (exempt and verdict in REPAIR_EXEMPT)


def _merge_queue_passed(checks: list[HeadCheck], classify: ChecksClassifier) -> bool:
    merge_queue_checks = [check for check in checks if check.get("event") == _MERGE_GROUP_EVENT]
    return bool(merge_queue_checks) and classify(merge_queue_checks) == _PASSED_CLASS


def _only_runnerless_checks_remain(checks: list[HeadCheck], is_pending: CheckPredicate) -> bool:
    unfinished = [check for check in checks if is_pending(check)]
    return bool(unfinished) and all(check.get("status") == _RUNNERLESS_STATUS for check in unfinished)


def settled_verdict(checks: list[HeadCheck], classify: ChecksClassifier, is_pending: CheckPredicate) -> str | None:
    # why: the merge queue fast-forwards main to the exact commit its merge_group run tested
    if _merge_queue_passed(checks, classify):
        return MERGE_QUEUE_GREEN
    if _only_runnerless_checks_remain(checks, is_pending):
        return QUEUED_ONLY
    return None
