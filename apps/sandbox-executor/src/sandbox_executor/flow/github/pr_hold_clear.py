from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_lifecycle import open_pr_lifecycle
from sandbox_executor.redaction import redact_agent_secrets

_ON_HOLD_MARKER_PREFIX = "<!-- holon-pr-on-hold:"
_HOLD_CLEARED_MARKER_PREFIX = "<!-- holon-pr-hold-cleared:"
_SUPERSEDED_MARKER_PREFIX = "<!-- holon-pr-superseded-by:"
_HOLD_CLEARED_HEADING = "Hold cleared: flow finished, do not merge yet"


@dataclass(frozen=True)
class _HoldCommentState:
    has_superseded: bool
    on_hold_count: int
    last_on_hold_idx: int
    last_cleared_idx: int


def hold_cleared_marker(on_hold_count: int) -> str:
    return f"<!-- holon-pr-hold-cleared:after-{on_hold_count} -->"


def _render_hold_cleared_comment(on_hold_count: int, head_sha: str) -> str:
    head = f"head `{head_sha}`" if head_sha else "a head that GitHub did not report"
    body = (
        f"**{_HOLD_CLEARED_HEADING}**\n\n"
        f"`holon flow` finished with approval at {head}. The independent acceptance check is still open, "
        "so this pull request must not be merged yet and is not to be taken out of draft before that check."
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


def _apply_hold_cleared_comment(
    adapter: GitHubAdapter,
    pr_ref: str,
    data: dict[str, Any],
    on_hold_count: int,
    log: Callable[[str], None],
) -> tuple[bool, bool, str | None]:
    comments, head_sha = data.get("comments"), str(data.get("headRefOid") or "")
    marker = hold_cleared_marker(on_hold_count)
    if _has_exact_marker(comments, marker):
        return True, False, None
    body = _render_hold_cleared_comment(on_hold_count, head_sha)
    res = adapter.gh_result(["pr", "comment", pr_ref, "--body", body])
    if res.ok:
        return False, True, None
    err = redact_agent_secrets(res.error or res.output or "gh pr comment failed")
    log(f"WARNING: Failed to post hold-cleared comment on PR {pr_ref}: {err}")
    return False, False, err


def clear_held_pr(
    adapter: GitHubAdapter,
    target: str,
    log: Callable[[str], None],
) -> dict[str, Any]:
    try:
        data, early_result = open_pr_lifecycle(adapter, target, log, "hold clear")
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
        already_commented, commented, comment_err = _apply_hold_cleared_comment(
            adapter, pr_ref, data, comment_state.on_hold_count, log
        )
        return {
            "target": pr_ref,
            "ok": comment_err is None,
            "skipped": False,
            "already_commented": already_commented,
            "commented": commented,
            "comment_error": comment_err,
        }
    except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError) as exc:
        err = redact_agent_secrets(str(exc))
        log(f"WARNING: Unexpected error clearing hold on PR {target}: {err}")
        return {"target": target, "ok": False, "skipped": False, "error": err}
