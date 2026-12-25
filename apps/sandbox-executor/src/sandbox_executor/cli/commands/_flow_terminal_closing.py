from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial
from typing import Any
from urllib.parse import quote, unquote

from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict
from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.pr_body_limit import file_list_within_body_limit
from sandbox_executor.redaction import redact_agent_secrets

READY_MARKER_PREFIX = "<!-- holon-pr-ready:"
_READY_MARKER_RE = re.compile(r"<!-- holon-pr-ready:(\S+) -->")
_SUPERSEDED_READY_MARKER_PREFIX = "<!-- holon-pr-ready-superseded:"
_CLOSING_KEYWORD = r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)"
_ISSUE_REFERENCE_PREFIX = r"(?:#|GH-|[\w.-]+/[\w.-]+#|https?://(?:www\.)?github\.com/[\w.-]+/[\w.-]+/issues/)"
_ISSUE_COMMENT_URL_RE = re.compile(r"issuecomment-(\d+)")
_COMMENTS_ENDPOINT = "repos/{owner}/{repo}/issues/comments"


def closing_reference_pattern(issue_number: int) -> re.Pattern[str]:
    reference = rf"(?P<reference>{_ISSUE_REFERENCE_PREFIX}{issue_number}(?!\d))"
    return re.compile(rf"{_CLOSING_KEYWORD}(?:\s*:\s*|\s+){reference}", re.IGNORECASE)


def _held_closing_match(issue_number: int, match: re.Match[str]) -> str:
    original = match.group(0)
    if original == f"Closes #{issue_number}":
        return f"Refs #{issue_number} <!-- holon-closes:{issue_number} -->"
    # why: the original is percent-encoded so a later hold cannot match the closing keyword inside the marker
    return f"Refs {match.group('reference')} <!-- holon-closes:{issue_number} {quote(original, safe='')} -->"


def comment_numeric_id(comment: dict[str, Any]) -> str | None:
    for key in ("databaseId", "id"):
        value = comment.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return str(value)
        if isinstance(value, str) and value.isdecimal() and int(value) > 0:
            return value
    url = comment.get("url")
    match = _ISSUE_COMMENT_URL_RE.search(url) if isinstance(url, str) else None
    return match.group(1) if match else None


def _read_pull_request_body(adapter: GitHubAdapter, pr_number: str) -> str | None:
    proc = adapter.gh(["pr", "view", str(pr_number), "--json", "body"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    return str(data.get("body") or "") if isinstance(data, dict) else None


def _rewrite_pull_request_body(adapter: GitHubAdapter, pr_number: str, rewrite: Callable[[str], str]) -> str | None:
    body = _read_pull_request_body(adapter, pr_number)
    if body is None:
        return "the pull request body could not be read"
    rewritten = rewrite(body)
    if rewritten == body:
        return None
    edited = adapter.gh_result(["pr", "edit", str(pr_number), "--body", file_list_within_body_limit(rewritten)])
    return None if edited.ok else redact_agent_secrets(edited.error or edited.output or "gh pr edit failed")


def hold_closing_keyword(adapter: GitHubAdapter, pr_number: str, issue_number: int) -> str | None:
    pattern = closing_reference_pattern(issue_number)
    held = partial(_held_closing_match, issue_number)
    return _rewrite_pull_request_body(adapter, pr_number, lambda body: pattern.sub(held, body))


def restore_closing_keyword(adapter: GitHubAdapter, pr_number: str, issue_number: int) -> str | None:
    pattern = re.compile(rf"Refs \S+ <!-- holon-closes:{issue_number}(?: (?P<original>\S+))? -->")

    def restored(match: re.Match[str]) -> str:
        original = match.group("original")
        return unquote(original) if original else f"Closes #{issue_number}"

    return _rewrite_pull_request_body(adapter, pr_number, lambda body: pattern.sub(restored, body))


def ready_comment_body(head_sha: str, acceptance_summary: str | None = None) -> str:
    body = (
        f"**Ready to merge** — head `{head_sha}` passed the terminal gate; "
        "this comment supersedes the earlier on-hold comment."
    )
    if acceptance_summary:
        body = f"{body}\n\nAcceptance: {acceptance_summary}"
    return f"{body}\n\n{READY_MARKER_PREFIX}{head_sha} -->"


def _ready_comments_at(comments: tuple[Any, ...], head_sha: str) -> list[dict[str, Any]]:
    marker = f"{READY_MARKER_PREFIX}{head_sha} -->"
    return [comment for comment in comments if isinstance(comment, dict) and marker in str(comment.get("body") or "")]


def post_ready_comment(adapter: GitHubAdapter, verdict: TerminalVerdict, acceptance_summary: str | None) -> str | None:
    if not verdict.head_sha:
        return None
    body = ready_comment_body(verdict.head_sha, acceptance_summary)
    posted = _ready_comments_at(verdict.comments, verdict.head_sha)
    if any(str(comment.get("body") or "").strip() == body for comment in posted):
        return None
    # why: a rerun at the same head with another acceptance verdict must not leave the earlier summary standing
    if posted:
        comment_id = comment_numeric_id(posted[0])
        if comment_id is None:
            return f"the Ready comment for head {verdict.head_sha} has no id to update"
        endpoint = f"{_COMMENTS_ENDPOINT}/{comment_id}"
        res = adapter.gh_result(["api", "-X", "PATCH", endpoint, "-f", f"body={body}"])
        return None if res.ok else redact_agent_secrets(res.error or res.output or "gh api PATCH failed")
    res = adapter.gh_result(["pr", "comment", verdict.pr_number, "--body", body])
    return None if res.ok else redact_agent_secrets(res.error or res.output or "gh pr comment failed")


def _ready_head_of(comment: Any) -> str | None:
    match = _READY_MARKER_RE.search(str(comment.get("body") or "")) if isinstance(comment, dict) else None
    return match.group(1) if match else None


def _withdraw_ready_comment(adapter: GitHubAdapter, comment: dict[str, Any], old_head: str, verdict_line: str) -> bool:
    comment_id = comment_numeric_id(comment)
    if comment_id is None:
        return False
    superseded_marker = f"{_SUPERSEDED_READY_MARKER_PREFIX}{old_head} -->"
    body = f"**Superseded** — the terminal gate now reports: {verdict_line}\n\n{superseded_marker}"
    return adapter.gh_result(["api", "-X", "PATCH", f"{_COMMENTS_ENDPOINT}/{comment_id}", "-f", f"body={body}"]).ok


def withdraw_ready_comments(
    adapter: GitHubAdapter, comments: tuple[Any, ...], current_head: str | None, verdict_line: str
) -> str | None:
    withdrawn_heads = [
        (comment, old_head)
        for comment in comments
        if (old_head := _ready_head_of(comment)) is not None and old_head != current_head
    ]
    failed_heads = [
        old_head
        for comment, old_head in withdrawn_heads
        if not _withdraw_ready_comment(adapter, comment, old_head, redact_agent_secrets(verdict_line))
    ]
    return f"the Ready comment for head {failed_heads[0]} could not be withdrawn" if failed_heads else None


def withdraw_every_ready_comment(adapter: GitHubAdapter, pr_number: str, verdict_line: str) -> str | None:
    # why: the comments are read again so a Ready comment posted earlier in this gate run is withdrawn too
    proc = adapter.gh(["pr", "view", str(pr_number), "--json", "comments"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    comments = data.get("comments") if isinstance(data, dict) else None
    if not isinstance(comments, list):
        return f"the comments of PR {pr_number} could not be read to withdraw the Ready comment"
    return withdraw_ready_comments(adapter, tuple(comments), None, verdict_line)
