from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from sandbox_executor.flow.github.mergeability_policy import mergeability_result


class _EventHubPrGetter(Protocol):
    def get_pr(self, pr_number: int, repo: str | None = None) -> dict[str, Any]: ...


def _is_event_hub_error(exc: BaseException) -> bool:
    # why: flow must not import orchestration (import-cycle ratchet); match EventHubClientError via MRO
    return any(cls.__name__ == "EventHubClientError" for cls in type(exc).__mro__)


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


def _event_hub_mergeability_or_probe(
    check_fn: Callable[[], dict[str, Any]],
    *,
    event_client: _EventHubPrGetter | None = None,
    repo: str | None = None,
    pr_number: int | None = None,
) -> dict[str, Any]:
    if event_client is None or not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
        return check_fn()
    try:
        snapshot = event_client.get_pr(pr_number, repo=repo)
    except RuntimeError as exc:
        if not _is_event_hub_error(exc):
            raise
        return check_fn()
    pr = _unwrap_pr_payload(snapshot)
    resolved = _mergeability_from_pr(pr, pr_number) if pr is not None else None
    return resolved if resolved is not None else check_fn()


def _mergeability_probe(check_fn: Callable[[], dict[str, Any]], rt: Any, state: Any) -> dict[str, Any]:
    pr_res = getattr(state, "pr_res", None)
    pr_number = pr_res.get("pr_number") if isinstance(pr_res, dict) else None
    return _event_hub_mergeability_or_probe(
        check_fn,
        event_client=getattr(rt, "event_client", None),
        repo=getattr(rt, "repo", None),
        pr_number=pr_number,
    )


# why: internal review-loop helper; alias avoids adding a package-level export to flow/lazy_exports.json
event_hub_mergeability_or_probe = _event_hub_mergeability_or_probe
