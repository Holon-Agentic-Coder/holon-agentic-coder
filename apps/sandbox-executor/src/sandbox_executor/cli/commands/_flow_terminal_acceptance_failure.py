from __future__ import annotations

from typing import Any

from sandbox_executor.cli.commands._flow_terminal_evidence import (
    ATTESTATION_UNREAD_REASON,
    NO_CHECKABLE_EVIDENCE_REASON,
    UNREADABLE_PATCH_REASON,
)
from sandbox_executor.cli.commands._flow_terminal_gate import (
    CHANGED_PATHS_UNREADABLE,
    changed_paths_unreadable_cause,
)

PR_PATCH_UNREADABLE = "pr_patch_unreadable"
ACCEPTANCE_RECORD_FAILED = "acceptance_record_failed"
ACCEPTANCE_UNVERIFIED = "acceptance_unverified"
_UNVERIFIED_CAUSES = {
    NO_CHECKABLE_EVIDENCE_REASON: "the pull request diff holds no checkable evidence for",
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


def unreadable_patch_fields(unreadable_boxes: list[str], unread_reason: str) -> dict[str, Any]:
    single_line_reason = " ".join(unread_reason.split())
    return {
        "unreadable_boxes": unreadable_boxes,
        "error": PR_PATCH_UNREADABLE,
        "cause": f"the patch of the pull request could not be read completely: {single_line_reason}",
    }


def _unread_patch_fields(unverified_boxes: list[dict[str, Any]], unread_reason: str | None) -> dict[str, Any]:
    unreadable_texts = [box["text"] for box in unverified_boxes if box["reason"] == UNREADABLE_PATCH_REASON]
    if not unreadable_texts or unread_reason is None:
        return {}
    return unreadable_patch_fields(unreadable_texts, unread_reason)


def unverified_evidence_fields(unverified_boxes: list[dict[str, Any]], unread_reason: str | None) -> dict[str, Any]:
    unread_fields = _unread_patch_fields(unverified_boxes, unread_reason)
    prose_causes = [
        f"{_UNVERIFIED_CAUSES[box['reason']]}: {box['text']}"
        for box in unverified_boxes
        if box["reason"] in _UNVERIFIED_CAUSES
    ]
    if not prose_causes:
        return unread_fields
    return {
        **unread_fields,
        "unverified_boxes": [box["text"] for box in unverified_boxes],
        "error": unread_fields.get("error", ACCEPTANCE_UNVERIFIED),
        "cause": "; ".join([*prose_causes, *filter(None, [unread_fields.get("cause")])]),
    }


def acceptance_record_failed_result(evaluated_result: dict[str, Any], failed_record: str) -> dict[str, Any]:
    return {
        **evaluated_result,
        "error": ACCEPTANCE_RECORD_FAILED,
        "cause": f"the acceptance verification could not be recorded: {failed_record} failed",
    }
