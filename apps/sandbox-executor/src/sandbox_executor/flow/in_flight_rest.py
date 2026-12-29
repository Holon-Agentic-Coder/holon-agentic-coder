from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from sandbox_executor.flow.github.merge import GhRunner
from sandbox_executor.github_rate_limit_scope import deferred_refusals_of_scope
from sandbox_executor.redaction import redact_agent_secrets

_OPEN_PULL_REQUESTS_ENDPOINT = "repos/{owner}/{repo}/pulls?state=open&per_page=100"
_PULL_REQUESTS_OF_BRANCH_ENDPOINT = "repos/{{owner}}/{{repo}}/pulls?state=all&head={{owner}}:{branch}&per_page={limit}"
_COMMAND = "gh api repos/{owner}/{repo}/pulls"
_FAILURE_DETAIL_LIMIT = 300
_REST_CLOSED = "closed"
_OPEN = "OPEN"
_MERGED = "MERGED"
_CLOSED = "CLOSED"

PullRequestRows = list[dict[str, Any]]


def forget_refusals_answered_over_rest() -> None:
    deferred = deferred_refusals_of_scope()
    # why: reads fail closed and run one after another, so every entry present belongs to the GraphQL refusal
    # why: that REST has just answered
    if deferred is not None:
        deferred.entries.clear()


def _listed_over_rest(run_gh: GhRunner, arguments: list[str], repo_dir: str) -> list[Any] | str:
    result = run_gh(["api", *arguments], repo_dir)
    if result.returncode != 0:
        detail = redact_agent_secrets((result.stderr or "").strip())[:_FAILURE_DETAIL_LIMIT]
        return f"'{_COMMAND}' failed: {detail or 'no output'}"
    try:
        answer = json.loads(result.stdout or "")
    except json.JSONDecodeError:
        return f"'{_COMMAND}' returned output that is not JSON"
    if not isinstance(answer, list):
        return f"'{_COMMAND}' returned JSON that is not a list"
    return answer


def _branch_of(row: dict[str, Any], side: str) -> str:
    branch = row.get(side)
    ref = branch.get("ref") if isinstance(branch, dict) else None
    return ref if isinstance(ref, str) else ""


def _state_of(row: dict[str, Any]) -> str:
    # why: a row without a state is read in the blocking direction
    if row.get("state") != _REST_CLOSED:
        return _OPEN
    return _MERGED if row.get("merged_at") else _CLOSED


def open_pull_requests_over_rest(run_gh: GhRunner, repo_dir: str) -> PullRequestRows | str:
    pages = _listed_over_rest(run_gh, ["--paginate", "--slurp", _OPEN_PULL_REQUESTS_ENDPOINT], repo_dir)
    if isinstance(pages, str):
        return pages
    if not all(isinstance(page, list) for page in pages):
        return f"'{_COMMAND}' returned a page that is not a list"
    forget_refusals_answered_over_rest()
    return [
        {"number": row.get("number"), "headRefName": _branch_of(row, "head"), "baseRefName": _branch_of(row, "base")}
        for page in pages
        for row in page
        if isinstance(row, dict)
    ]


def pull_requests_of_branch_over_rest(run_gh: GhRunner, repo_dir: str, head: str, limit: int) -> PullRequestRows | str:
    endpoint = _PULL_REQUESTS_OF_BRANCH_ENDPOINT.format(branch=quote(head, safe=""), limit=limit)
    rows = _listed_over_rest(run_gh, [endpoint], repo_dir)
    if isinstance(rows, str):
        return rows
    forget_refusals_answered_over_rest()
    return [
        {"number": row.get("number"), "headRefName": _branch_of(row, "head"), "state": _state_of(row)}
        for row in rows
        if isinstance(row, dict)
    ]
