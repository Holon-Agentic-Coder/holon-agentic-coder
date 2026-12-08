from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.github.adapter import (
    GitHubAdapter,
    parse_gh_json,
    pr_lifecycle_view,
    pr_post_comment,
    pr_set_draft_state,
)
from sandbox_executor.redaction import redact_agent_secrets

_ON_HOLD_MARKER_PREFIX = "<!-- holon-pr-on-hold:"
_HOLD_CLEARED_MARKER_PREFIX = "<!-- holon-pr-hold-cleared:"
_SUPERSEDED_MARKER_PREFIX = "<!-- holon-pr-superseded-by:"


@dataclass(frozen=True)
class _HoldCommentState:
    has_superseded: bool
    on_hold_count: int
    last_on_hold_idx: int
    last_cleared_idx: int


def hold_cleared_marker(on_hold_count: int) -> str:
    return f"<!-- holon-pr-hold-cleared:after-{on_hold_count} -->"


def _render_hold_cleared_comment(on_hold_count: int) -> str:
    body = (
        "**Hold Cleared — Ready for Merge**\n\n"
        "This PR completed `holon flow` with approval and is ready for review and merge."
    )
    return f"{body}\n\n{hold_cleared_marker(on_hold_count)}"


def _inspect_hold_comments(comments: Any) -> _HoldCommentState:
    if not isinstance(comments, list):
        return _HoldCommentState(False, 0, -1, -1)
    has_superseded = False
    on_hold_count = 0
    last_on_hold_idx = -1
    last_cleared_idx = -1
    for idx, item in enumerate(comments):
        if not isinstance(item, dict):
            continue
        body = str(item.get("body") or "")
        if _SUPERSEDED_MARKER_PREFIX in body:
            has_superseded = True
        if _ON_HOLD_MARKER_PREFIX in body:
            on_hold_count += 1
            last_on_hold_idx = idx
        if _HOLD_CLEARED_MARKER_PREFIX in body:
            last_cleared_idx = idx
    return _HoldCommentState(has_superseded, on_hold_count, last_on_hold_idx, last_cleared_idx)


def _has_exact_marker(comments: Any, marker: str) -> bool:
    if not isinstance(comments, list):
        return False
    return any(isinstance(item, dict) and marker in str(item.get("body") or "") for item in comments)


def _apply_ready_state(
    adapter: GitHubAdapter,
    pr_ref: str,
    is_draft: bool,
    log: Callable[[str], None],
) -> tuple[bool, bool, str | None]:
    if not is_draft:
        return True, False, None
    res = pr_set_draft_state(adapter, pr_ref, draft=False)
    if res.ok:
        return False, True, None
    err = redact_agent_secrets(res.error or res.output or "gh pr ready failed")
    log(f"WARNING: Failed to mark PR {pr_ref} ready: {err}")
    return False, False, err


def _apply_hold_cleared_comment(
    adapter: GitHubAdapter,
    pr_ref: str,
    comments: Any,
    on_hold_count: int,
    log: Callable[[str], None],
) -> tuple[bool, bool, str | None]:
    marker = hold_cleared_marker(on_hold_count)
    if _has_exact_marker(comments, marker):
        return True, False, None
    res = pr_post_comment(adapter, pr_ref, _render_hold_cleared_comment(on_hold_count))
    if res.ok:
        return False, True, None
    err = redact_agent_secrets(res.error or res.output or "gh pr comment failed")
    log(f"WARNING: Failed to post hold-cleared comment on PR {pr_ref}: {err}")
    return False, False, err


def _fetch_open_pr(
    adapter: GitHubAdapter,
    target: str,
    log: Callable[[str], None],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not adapter.available:
        return None, {"target": target, "ok": False, "skipped": True, "reason": "gh_unavailable"}
    view = pr_lifecycle_view(adapter, target)
    if not view.ok:
        err = redact_agent_secrets(view.error or view.output or "gh pr view failed")
        log(f"WARNING: Failed to inspect PR {target} for hold clear: {err}")
        return None, {"target": target, "ok": False, "skipped": False, "error": err}
    data = parse_gh_json(view.stdout)
    if not isinstance(data, dict):
        err = "invalid gh pr view JSON"
        log(f"WARNING: Failed to inspect PR {target} for hold clear: {err}")
        return None, {"target": target, "ok": False, "skipped": False, "error": err}
    if str(data.get("state") or "").upper() != "OPEN":
        return None, {"target": target, "ok": True, "skipped": True, "reason": "not_open"}
    return data, None


def clear_held_pr(
    adapter: GitHubAdapter,
    target: str,
    log: Callable[[str], None],
) -> dict[str, Any]:
    try:
        data, early_result = _fetch_open_pr(adapter, target, log)
        if early_result is not None or data is None:
            return early_result or {"target": target, "ok": False, "skipped": False, "error": "invalid gh pr view JSON"}
        pr_ref = str(data.get("number") or target)
        comments = data.get("comments")
        comment_state = _inspect_hold_comments(comments)
        if comment_state.has_superseded:
            return {"target": pr_ref, "ok": True, "skipped": True, "reason": "superseded"}
        is_draft = bool(data.get("isDraft"))
        has_uncleared_on_hold = comment_state.last_on_hold_idx > comment_state.last_cleared_idx
        if not is_draft and not has_uncleared_on_hold:
            return {"target": pr_ref, "ok": True, "skipped": True, "reason": "not_held"}
        already_ready, marked_ready, ready_err = _apply_ready_state(adapter, pr_ref, is_draft, log)
        already_commented, commented, comment_err = _apply_hold_cleared_comment(
            adapter, pr_ref, comments, comment_state.on_hold_count, log
        )
        return {
            "target": pr_ref,
            "ok": ready_err is None and comment_err is None,
            "skipped": False,
            "already_ready": already_ready,
            "marked_ready": marked_ready,
            "already_commented": already_commented,
            "commented": commented,
            "ready_error": ready_err,
            "comment_error": comment_err,
        }
    except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError) as exc:
        err = redact_agent_secrets(str(exc))
        log(f"WARNING: Unexpected error clearing hold on PR {target}: {err}")
        return {"target": target, "ok": False, "skipped": False, "error": err}
