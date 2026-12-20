from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sandbox_executor.flow.github.mergeability_policy import mergeability_result
from sandbox_executor.orchestration.event_hub_client import EventHubClient, EventHubClientError


def _unwrap_pr_payload(snapshot: Any) -> dict[str, Any] | None:
    if not isinstance(snapshot, dict):
        return None
    inner = snapshot.get("pr")
    return inner if isinstance(inner, dict) else snapshot


def _normalise_pr_state(pr: dict[str, Any]) -> str:
    if pr.get("merged") or pr.get("merged_at") or pr.get("mergedAt"):
        return "MERGED"
    return str(pr.get("state") or "").upper()


def _normalise_mergeable(raw: Any) -> str | None:
    if raw is True:
        return "MERGEABLE"
    if raw is False:
        return "CONFLICTING"
    if isinstance(raw, str):
        upper = raw.strip().upper()
        if upper in {"MERGEABLE", "CONFLICTING"}:
            return upper
    return None


def _normalise_merge_state_status(pr: dict[str, Any]) -> str | None:
    raw = pr.get("mergeStateStatus")
    if not isinstance(raw, str) or not raw.strip():
        raw = pr.get("mergeable_state")
    if isinstance(raw, str):
        upper = raw.strip().upper()
        if upper and upper != "UNKNOWN":
            return upper
    return None


def _mergeability_from_pr(pr: dict[str, Any], pr_number: int) -> dict[str, Any] | None:
    pr_state = _normalise_pr_state(pr)
    raw_num = pr.get("number")
    resolved_num = raw_num if isinstance(raw_num, int) and not isinstance(raw_num, bool) else pr_number
    if pr_state in {"MERGED", "CLOSED"}:
        return mergeability_result(
            "UNKNOWN", "UNKNOWN", source="event_hub", gh_view={"number": resolved_num, "state": pr_state}
        )
    mergeable = _normalise_mergeable(pr.get("mergeable"))
    merge_state = _normalise_merge_state_status(pr)
    if mergeable is None and merge_state is None:
        return None
    if mergeable is None:
        mergeable = "CONFLICTING" if merge_state == "DIRTY" else "UNKNOWN"
    if merge_state is None:
        merge_state = "DIRTY" if mergeable == "CONFLICTING" else "UNKNOWN"
    return mergeability_result(
        mergeable,
        merge_state,
        source="event_hub",
        gh_view={"number": resolved_num, "state": pr_state or "OPEN"},
    )


def event_hub_mergeability_or_probe(
    check_fn: Callable[[], dict[str, Any]],
    *,
    event_client: EventHubClient | None = None,
    repo: str | None = None,
    pr_number: int | None = None,
) -> dict[str, Any]:
    if event_client is None or not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
        return check_fn()
    try:
        snapshot = event_client.get_pr(pr_number, repo=repo)
    except EventHubClientError:
        return check_fn()
    pr = _unwrap_pr_payload(snapshot)
    resolved = _mergeability_from_pr(pr, pr_number) if pr is not None else None
    return resolved if resolved is not None else check_fn()
