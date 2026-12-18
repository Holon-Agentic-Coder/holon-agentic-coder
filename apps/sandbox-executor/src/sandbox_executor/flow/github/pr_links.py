from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

_NAME = r"[A-Za-z0-9_.-]+"
_ISSUE_REFERENCE = re.compile(rf"(?:(?:(?P<owner>{_NAME})/)?(?P<repo>{_NAME}))?#(?P<number>\d+)")
_CANONICAL_ISSUE = re.compile(rf"{_NAME}/{_NAME}#[1-9]\d*")
_PULL_REQUEST_URL = re.compile(rf"https://github\.com/{_NAME}/(?P<name>{_NAME})/pull/\d+")
_SHORT_REPO_NAMES = {"holon-agentic-coder": "hac", "holon-coherence": "coh"}
ACCEPTED_ISSUE_FORMS = "<repo>#<number>, <owner>/<repo>#<number> or #<number>"


@dataclass(frozen=True)
class IssueReference:
    owner: str | None
    repo: str | None
    number: int


@dataclass(frozen=True)
class PullRequestLinks:
    closing_issue: str | None
    superseded: tuple[int, ...]
    origin_slug: str | None = None

    @property
    def is_empty(self) -> bool:
        return self.closing_issue is None and not self.superseded


def parse_issue_reference(text: str) -> IssueReference:
    match = _ISSUE_REFERENCE.fullmatch(str(text).strip())
    if match is None or int(match["number"]) < 1:
        raise ValueError(f"expected an issue as {ACCEPTED_ISSUE_FORMS}, got {text!r}")
    return IssueReference(owner=match["owner"], repo=match["repo"], number=int(match["number"]))


def qualify_issue_reference(reference: IssueReference, origin_slug: str | None) -> str:
    if reference.owner is not None and reference.repo is not None:
        return f"{reference.owner}/{reference.repo}#{reference.number}"
    if origin_slug is None:
        raise ValueError(
            "the issue names no owner and the target repository has no github.com 'origin' remote; add a github.com "
            "'origin' remote to the target repository or pass --issue <owner>/<repo>#<number>"
        )
    origin_owner, origin_repo = origin_slug.split("/", 1)
    return f"{origin_owner}/{reference.repo or origin_repo}#{reference.number}"


def _positive_numbers(values: Iterable[Any]) -> tuple[int, ...]:
    numbers = {value for value in values if isinstance(value, int) and not isinstance(value, bool) and value > 0}
    return tuple(sorted(numbers))


def _canonical_issue(closing_issue: Any) -> str | None:
    if isinstance(closing_issue, str) and _CANONICAL_ISSUE.fullmatch(closing_issue):
        return closing_issue
    return None


def pull_request_links(
    closing_issue: Any, superseded: Iterable[Any], origin_slug: str | None = None
) -> PullRequestLinks:
    return PullRequestLinks(
        closing_issue=_canonical_issue(closing_issue), superseded=_positive_numbers(superseded), origin_slug=origin_slug
    )


def _closes_work_item(links: PullRequestLinks, closed_work_item: int | None) -> bool:
    if links.closing_issue is None or links.origin_slug is None or closed_work_item is None:
        return False
    # why: GitHub owner and repository names are case-insensitive
    return links.closing_issue.casefold() == f"{links.origin_slug}#{closed_work_item}".casefold()


def _supersedes_line(number: int, origin_slug: str | None) -> str:
    if origin_slug is None or "/" not in origin_slug:
        return f"Supersedes #{number}"
    return f"Supersedes {short_repo_name(origin_slug.rpartition('/')[2])}#{number}"


def link_lines(
    links: PullRequestLinks, existing_lines: Iterable[str], closed_work_item: int | None = None
) -> list[str]:
    candidates = [_supersedes_line(number, links.origin_slug) for number in links.superseded]
    # why: the Linked Issue section's 'Closes #<work_item>' already closes the same origin issue
    if links.closing_issue is not None and not _closes_work_item(links, closed_work_item):
        candidates.append(f"Closes {links.closing_issue}")
    existing = set(existing_lines)
    return [line for line in candidates if line not in existing]


def short_repo_name(repo_name: str) -> str:
    return _SHORT_REPO_NAMES.get(repo_name, repo_name)


def repo_name_from_pull_request_url(url: Any) -> str | None:
    match = _PULL_REQUEST_URL.fullmatch(url.strip()) if isinstance(url, str) else None
    return match["name"] if match else None


def superseded_by_sentence(replacement_pr: int, pr_url: str | None) -> str:
    repo_name = repo_name_from_pull_request_url(pr_url)
    if repo_name is None:
        return f"Superseded by #{replacement_pr}"
    return f"Superseded by {short_repo_name(repo_name)}#{replacement_pr}: {pr_url}"
