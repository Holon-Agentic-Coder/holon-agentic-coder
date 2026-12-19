from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from sandbox_executor.flow.github.pr_links import IssueReference, qualify_issue_reference
from sandbox_executor.flow.github.watch_merges import MergeWatchError, repo_from_remote

_NAME = r"[A-Za-z0-9_.-]+"
_CLOSING_KEYWORD = r"(?<![\w/-])(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b"
_ISSUE_URL = rf"https?://github\.com/(?P<url_owner>{_NAME})/(?P<url_repo>{_NAME})/issues/(?P<url_number>\d+)"
_SHORT_ISSUE = rf"(?:(?:(?P<owner>{_NAME})/)?(?P<repo>{_NAME}))?#(?P<number>\d+)"
_CLOSING_REFERENCE = re.compile(rf"{_CLOSING_KEYWORD}:?\s+(?:{_ISSUE_URL}|{_SHORT_ISSUE})(?!\d)", re.IGNORECASE)
_BODY_POSITION = 4


def _reference_of(match: re.Match[str]) -> IssueReference:
    if match["url_number"] is not None:
        return IssueReference(owner=match["url_owner"], repo=match["url_repo"], number=int(match["url_number"]))
    return IssueReference(owner=match["owner"], repo=match["repo"], number=int(match["number"]))


def _closed_issue_label(reference: IssueReference, origin_slug: str | None) -> str:
    if reference.owner is not None or origin_slug is not None:
        return qualify_issue_reference(reference, origin_slug)
    return f"{reference.repo or ''}#{reference.number}"


def _is_launched_issue(reference: IssueReference, label: str, launched_issue: str, origin_slug: str | None) -> bool:
    if reference.owner is not None or origin_slug is not None:
        return label.casefold() == launched_issue.casefold()
    launched_path, _, launched_number = launched_issue.rpartition("#")
    launched_repo = launched_path.partition("/")[2]
    same_repo = reference.repo is None or reference.repo.casefold() == launched_repo.casefold()
    return same_repo and str(reference.number) == launched_number


def foreign_closing_issues(body: str, launched_issue: str, origin_slug: str | None) -> list[str]:
    foreign: dict[str, str] = {}
    for match in _CLOSING_REFERENCE.finditer(body):
        reference = _reference_of(match)
        if reference.number < 1:
            continue
        label = _closed_issue_label(reference, origin_slug)
        if not _is_launched_issue(reference, label, launched_issue, origin_slug):
            foreign.setdefault(label.casefold(), label)
    return list(foreign.values())


def refusal_message(launched_issue: str, foreign: list[str]) -> str:
    return (
        f"the pull request body closes {', '.join(foreign)}, but this flow was launched for {launched_issue}; "
        "change the closing keyword to Refs or relaunch for that issue"
    )


def _origin_slug_of(context: Any) -> str | None:
    if context.target_worktree is None:
        return None
    # why: an unknown origin still compares bare references by number, so the guard narrows instead of switching off
    try:
        return repo_from_remote(context.target_worktree)
    except (MergeWatchError, OSError):
        return None


def _refused_result(launched_issue: str, foreign: list[str]) -> dict[str, Any]:
    return {
        "attempted": True,
        "success": False,
        "action": "refused",
        "pr_number": None,
        "output": refusal_message(launched_issue, foreign),
        "pr_url": None,
    }


def _body_of(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    return args[_BODY_POSITION] if len(args) > _BODY_POSITION else kwargs.get("body", "")


def guard_closing_issue(create: Callable[..., dict[str, Any]], context: Any) -> Callable[..., dict[str, Any]]:
    def guarded(*args: Any, **kwargs: Any) -> dict[str, Any]:
        launched_issue = context.closing_issue
        body = _body_of(args, kwargs)
        if launched_issue is None or not _CLOSING_REFERENCE.search(body):
            return create(*args, **kwargs)
        foreign = foreign_closing_issues(body, launched_issue, _origin_slug_of(context))
        if foreign:
            return _refused_result(launched_issue, foreign)
        return create(*args, **kwargs)

    return guarded
