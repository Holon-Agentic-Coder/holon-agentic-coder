from __future__ import annotations

import dataclasses as _dataclasses
import re as _re
from typing import Any as _Any

from sandbox_executor.flow.context import FlowContext as _FlowContext
from sandbox_executor.flow.criterion_evidence import _cache_issue_view
from sandbox_executor.flow.github.adapter import parse_gh_json as _parse_gh_json
from sandbox_executor.flow.github.pr_links import IssueReference as _IssueReference
from sandbox_executor.flow.github.pr_links import parse_issue_reference as _parse_issue_reference
from sandbox_executor.flow.github.pr_links import qualify_issue_reference as _qualify_issue_reference
from sandbox_executor.flow.github.watch_merges import MergeWatchError as _MergeWatchError
from sandbox_executor.flow.github.watch_merges import repo_from_remote as _repo_from_remote
from sandbox_executor.flow.issue_criteria import collect_issue_boxes as _collect_issue_boxes
from sandbox_executor.flow.issue_criteria import intent_criteria as _intent_criteria
from sandbox_executor.flow.issue_criteria import is_among_intent_criteria as _is_among_intent_criteria
from sandbox_executor.flow.issue_criteria import is_superseded as _is_superseded
from sandbox_executor.flow.issue_criteria import resolve_issue_number as _resolve_issue_number
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.knowledge.records import validated_work_item as _validated_work_item
from sandbox_executor.plan_paths import bare_branch as _bare_branch
from sandbox_executor.redaction import redact_agent_secrets as _redact
from sandbox_executor.split_part import split_part_of as _split_part_of

_NAME = r"[A-Za-z0-9_.-]+"
_CLOSING_KEYWORD = r"(?<![\w/-])(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b"
_ISSUE_URL = rf"https?://(?:www\.)?github\.com/(?P<url_owner>{_NAME})/(?P<url_repo>{_NAME})/issues/(?P<url_number>\d+)"
_GH_ISSUE = r"GH-(?P<gh_number>\d+)"
_SHORT_ISSUE = rf"(?:(?:(?P<owner>{_NAME})/)?(?P<repo>{_NAME}))?#(?P<number>\d+)"
_CLOSING_REFERENCE = _re.compile(
    rf"{_CLOSING_KEYWORD}(?:\s*:\s*|\s+)(?P<reference>{_ISSUE_URL}|{_GH_ISSUE}|{_SHORT_ISSUE})(?!\d)",
    _re.IGNORECASE,
)


@_dataclasses.dataclass(frozen=True)
class _LinkedIssue:
    number: int
    repo_slug: str | None
    repo_name: str | None


def _origin_slug_of(context: _FlowContext) -> str | None:
    if context.target_worktree is None:
        return None
    # why: an unknown origin still allows bare-number matching and default gh repo resolution
    try:
        return _repo_from_remote(context.target_worktree)
    except (_MergeWatchError, OSError):
        return None


def _linked_from_closing_issue(raw: str, origin_slug: str | None) -> _LinkedIssue | None:
    try:
        ref = _parse_issue_reference(raw)
    except ValueError:
        return None
    if ref.owner is not None and ref.repo is not None:
        return _LinkedIssue(number=ref.number, repo_slug=f"{ref.owner}/{ref.repo}", repo_name=ref.repo)
    if ref.repo is not None:
        repo_slug = f"{origin_slug.split('/', 1)[0]}/{ref.repo}" if origin_slug and "/" in origin_slug else None
        return _LinkedIssue(number=ref.number, repo_slug=repo_slug, repo_name=ref.repo)
    repo_name = origin_slug.split("/", 1)[1] if origin_slug and "/" in origin_slug else None
    return _LinkedIssue(number=ref.number, repo_slug=origin_slug, repo_name=repo_name)


def _resolve_linked_issue(context: _FlowContext, origin_slug: str | None) -> _LinkedIssue | None:
    closing_issue = getattr(context, "closing_issue", None)
    if isinstance(closing_issue, str) and closing_issue.strip():
        linked = _linked_from_closing_issue(closing_issue, origin_slug)
        if linked is not None:
            return linked
    try:
        work_item = _validated_work_item(context.intent_data.get("work_item"))
    except ValueError:
        work_item = None
    number = work_item if work_item is not None else _resolve_issue_number(context)
    if number is None:
        return None
    repo_name = origin_slug.split("/", 1)[1] if origin_slug and "/" in origin_slug else None
    return _LinkedIssue(number=number, repo_slug=origin_slug, repo_name=repo_name)


def _reference_of(match: _re.Match[str]) -> _IssueReference:
    if match["url_number"] is not None:
        return _IssueReference(owner=match["url_owner"], repo=match["url_repo"], number=int(match["url_number"]))
    if match["gh_number"] is not None:
        return _IssueReference(owner=None, repo=None, number=int(match["gh_number"]))
    return _IssueReference(owner=match["owner"], repo=match["repo"], number=int(match["number"]))


def _matches_linked_issue(ref: _IssueReference, target: _LinkedIssue, origin_slug: str | None) -> bool:
    if ref.number < 1 or ref.number != target.number:
        return False
    if ref.owner is not None or origin_slug is not None:
        if target.repo_slug is None:
            return False
        label = _qualify_issue_reference(ref, origin_slug)
        return label.casefold() == f"{target.repo_slug}#{target.number}".casefold()
    if ref.repo is None:
        return True
    return target.repo_name is not None and ref.repo.casefold() == target.repo_name.casefold()


def _rewrite_closing_keywords(body: str, target: _LinkedIssue, origin_slug: str | None) -> str:
    def _replace(match: _re.Match[str]) -> str:
        if _matches_linked_issue(_reference_of(match), target, origin_slug):
            return f"Refs {match.group('reference')}"
        return match.group(0)

    return _CLOSING_REFERENCE.sub(_replace, body)


def _issue_view_args(target: _LinkedIssue, origin_slug: str | None) -> list[str]:
    args = ["issue", "view", str(target.number)]
    if target.repo_slug is not None and (origin_slug is None or target.repo_slug.casefold() != origin_slug.casefold()):
        args.extend(["--repo", target.repo_slug])
    args.extend(["--json", "body,comments"])
    return args


def _read_issue_view(rt: _LoopRuntime, args: list[str]) -> tuple[dict[str, _Any] | None, str | None]:
    try:
        proc = rt.github.gh(args)
    except (OSError, ValueError) as exc:
        return None, _redact(str(exc) or type(exc).__name__)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        return None, _redact(detail)
    data = _parse_gh_json(proc.stdout)
    if not isinstance(data, dict):
        return None, "invalid JSON from gh issue view"
    return data, None


def _fetch_issue_data(
    rt: _LoopRuntime, target: _LinkedIssue, origin_slug: str | None
) -> tuple[dict[str, _Any] | None, str | None]:
    args = _issue_view_args(target, origin_slug)
    data, error = _read_issue_view(rt, args)
    if "--repo" not in args:
        _cache_issue_view(rt.context, rt.github, target.number, data if error is None else None)
    return data, error


def _is_split_part_plan_pr(rt: _LoopRuntime) -> bool:
    part = _split_part_of(rt.context.target_worktree or "", rt.context.intent_data)
    return part is not None and _bare_branch(rt.target_branch) == part.plan_branch


def _has_uncovered_criteria(issue_data: dict[str, _Any], context: _FlowContext) -> bool:
    listed = _intent_criteria(context)
    if not listed:
        return False
    for box in _collect_issue_boxes(issue_data):
        text = str(box["text"])
        if not _is_superseded(text) and not _is_among_intent_criteria(text, listed):
            return True
    return False


def _apply_partial_intent_refs(rt: _LoopRuntime, pr_text: tuple[str, str]) -> tuple[str, str]:
    title, body = pr_text
    if (
        rt.effective_dry_run
        or not rt.ci_seams.pr_allowed
        or not rt.auto_pr
        or not rt.github.available
        or not _CLOSING_REFERENCE.search(body)
        or _is_split_part_plan_pr(rt)
    ):
        return pr_text
    origin_slug = _origin_slug_of(rt.context)
    target = _resolve_linked_issue(rt.context, origin_slug)
    if target is None:
        return pr_text
    rewritten = _rewrite_closing_keywords(body, target, origin_slug)
    if rewritten == body:
        return pr_text
    issue_data, error = _fetch_issue_data(rt, target, origin_slug)
    if error is not None or issue_data is None:
        issue_label = f"{target.repo_slug}#{target.number}" if target.repo_slug else f"#{target.number}"
        rt.context.log(
            f"[Review Loop] Could not read linked issue {issue_label} ({error}); rewriting closing keywords to Refs."
        )
        return title, rewritten
    if _has_uncovered_criteria(issue_data, rt.context):
        return title, rewritten
    return pr_text
