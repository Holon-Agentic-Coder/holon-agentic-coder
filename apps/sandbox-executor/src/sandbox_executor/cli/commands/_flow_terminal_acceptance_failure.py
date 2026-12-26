from __future__ import annotations

from typing import Any

from sandbox_executor.cli.commands._flow_terminal_evidence import ATTESTATION_UNREAD_REASON
from sandbox_executor.cli.commands._flow_terminal_gate import (
    CHANGED_PATHS_UNREADABLE,
    changed_paths_unreadable_cause,
)
from sandbox_executor.cli.commands._flow_terminal_record import (
    ACCEPTANCE_CHECK_RECORD_MISSING,
    ACCEPTANCE_CRITERIA_NOT_PARSED,
    NO_RECORD_REASON,
)

ACCEPTANCE_RECORD_FAILED = "acceptance_record_failed"
ACCEPTANCE_UNVERIFIED = "acceptance_unverified"
_UNVERIFIED_CAUSES = {
    NO_RECORD_REASON: "no acceptance check verdict covers the head for",
    ATTESTATION_UNREAD_REASON: "the merged state of the pull request attesting it could not be read for",
}


def _unverified_result(issue_number: int, head_sha: str) -> dict[str, Any]:
    return {"checked": True, "all_met": False, "issue_number": issue_number, "head_sha": head_sha, "boxes": []}


def issue_not_fetched_result(issue_number: int, head_sha: str) -> dict[str, Any]:
    return {
        **_unverified_result(issue_number, head_sha),
        "unmet_boxes": [f"failed to fetch linked issue #{issue_number} for acceptance verification"],
        "error": "issue_fetch_failed",
    }


def changed_paths_not_read_result(issue_number: int, head_sha: str, failure: str) -> dict[str, Any]:
    return {
        **_unverified_result(issue_number, head_sha),
        "unmet_boxes": [],
        "error": CHANGED_PATHS_UNREADABLE,
        "cause": changed_paths_unreadable_cause(failure),
    }


def unverified_evidence_fields(unverified_boxes: list[dict[str, Any]]) -> dict[str, Any]:
    causes = [f"{_UNVERIFIED_CAUSES[box['reason']]}: {box['text']}" for box in unverified_boxes]
    if not causes:
        return {}
    return {
        "unverified_boxes": [box["text"] for box in unverified_boxes],
        "error": ACCEPTANCE_UNVERIFIED,
        "cause": "; ".join(causes),
    }


def acceptance_record_failed_result(evaluated_result: dict[str, Any], failed_record: str) -> dict[str, Any]:
    return {
        **evaluated_result,
        "error": ACCEPTANCE_RECORD_FAILED,
        "cause": f"the acceptance verification could not be recorded: {failed_record}",
    }


def criteria_not_parsed_result(issue_number: int, head_sha: str) -> dict[str, Any]:
    return {
        **_unverified_result(issue_number, head_sha),
        "unmet_boxes": [],
        "error": ACCEPTANCE_CRITERIA_NOT_PARSED,
        "cause": f"{ACCEPTANCE_CRITERIA_NOT_PARSED}: linked issue #{issue_number} holds no parsed acceptance criterion",
    }


def record_missing_result(
    issue_number: int, head_sha: str, missing_cause: str, unverified_boxes: list[str]
) -> dict[str, Any]:
    return {
        **_unverified_result(issue_number, head_sha),
        "unmet_boxes": [],
        "unverified_boxes": unverified_boxes,
        "error": ACCEPTANCE_CHECK_RECORD_MISSING,
        "cause": f"{ACCEPTANCE_CHECK_RECORD_MISSING}: {missing_cause}",
    }
