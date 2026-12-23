from __future__ import annotations

from typing import Any

from sandbox_executor.cli.commands._flow_terminal_gate import (
    CHANGED_PATHS_UNREADABLE,
    changed_paths_unreadable_cause,
)

PR_PATCH_UNREADABLE = "pr_patch_unreadable"
ACCEPTANCE_RECORD_FAILED = "acceptance_record_failed"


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


def acceptance_record_failed_result(evaluated_result: dict[str, Any], failed_record: str) -> dict[str, Any]:
    return {
        **evaluated_result,
        "error": ACCEPTANCE_RECORD_FAILED,
        "cause": f"the acceptance verification could not be recorded: {failed_record} failed",
    }
