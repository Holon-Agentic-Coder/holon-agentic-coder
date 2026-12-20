from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.event_hub_client import EventHubClient, EventHubClientError
from sandbox_executor.orchestration.superseded_pr_settlement import (
    REPLACEMENT_CLOSED_UNMERGED,
    REPLACEMENT_MERGED,
    REPLACEMENT_OPEN,
)
from sandbox_executor.orchestration.superseded_prs import OpenPullRequest

GhRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]

OPEN_PULL_REQUEST_FIELDS = "number,headRefName,body,comments,files,isDraft,isCrossRepository"
REPLACEMENT_FIELDS = "state,url,mergeCommit,comments"
CLOSING_REFERENCE = re.compile(r"\b(?:Closes|Refs) #(?P<number>[1-9]\d*)")
STATE_BY_GH = {"MERGED": REPLACEMENT_MERGED, "CLOSED": REPLACEMENT_CLOSED_UNMERGED, "OPEN": REPLACEMENT_OPEN}
# why: the branch name comes from a pull request, so it must never start with '-' and be read as a git option
SAFE_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
# why: mirrors superseded_pr_settlement.closed_by_marker, which a test pins against this pattern
CLOSED_BY_MARKER = re.compile(r"<!-- holon-pr-closed-superseded-by:#(?P<number>[1-9]\d*) -->")


@dataclass(frozen=True)
class HeadedPullRequest(OpenPullRequest):
    head_ref_name: str = ""
    is_cross_repository: bool = False


@dataclass(frozen=True)
class ReplacementSnapshot:
    state: str
    url: str
    merge_commit: str
    closed_by: int | None = None


@dataclass(frozen=True)
class PullRequestActions:
    comment_on: Callable[[int, str], None]
    close: Callable[[int], None]
    prune: Callable[[int], None]


def run_gh(args: Sequence[str], worktree: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["gh", *args], cwd=worktree, capture_output=True, text=True, check=False)


def run_git(args: Sequence[str], worktree: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=worktree, capture_output=True, text=True, check=False)


def card_id_from_body(number: int, body: str) -> str:
    reference = CLOSING_REFERENCE.search(body)
    return reference["number"] if reference else f"pr-{number}"


def read_open_pull_requests(
    gh: GhRunner,
    *,
    event_client: EventHubClient | None = None,
    repo: str | None = None,
) -> tuple[OpenPullRequest, ...] | None:
    if event_client is not None:
        cached = _open_prs_from_event_hub(event_client, repo)
        if cached is not None:
            return cached
    payload = _json_output(gh(["pr", "list", "--state", "open", "--limit", "200", "--json", OPEN_PULL_REQUEST_FIELDS]))
    if not isinstance(payload, list):
        return None
    return tuple(_pull_request_from_row(row) for row in payload)


def read_replacement(
    gh: GhRunner,
    number: int,
    *,
    event_client: EventHubClient | None = None,
    repo: str | None = None,
) -> ReplacementSnapshot | None:
    if event_client is not None:
        cached = _replacement_from_event_hub(event_client, number, repo)
        if cached is not None:
            return cached
    payload = _json_output(gh(["pr", "view", str(number), "--json", REPLACEMENT_FIELDS]))
    if not isinstance(payload, dict) or payload.get("state") not in STATE_BY_GH:
        return None
    return ReplacementSnapshot(
        state=STATE_BY_GH[payload["state"]],
        url=str(payload.get("url") or ""),
        merge_commit=str((payload.get("mergeCommit") or {}).get("oid") or ""),
        closed_by=_closed_by(_comment_bodies(payload)),
    )


def pull_request_actions(gh: GhRunner, git: GhRunner, branches: Mapping[int, str]) -> PullRequestActions:
    return PullRequestActions(
        comment_on=partial(_comment_on, gh),
        close=partial(_close, gh),
        prune=partial(_prune, git, branches),
    )


def _json_output(completed: subprocess.CompletedProcess[str]) -> Any:
    if completed.returncode != 0:
        return None
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None


def _pull_request_from_row(row: Mapping[str, Any]) -> HeadedPullRequest:
    number = int(row["number"])
    body = row.get("body") or ""
    return HeadedPullRequest(
        number=number,
        card_id=card_id_from_body(number, body),
        body=body,
        comments=_comment_bodies(row),
        files=tuple(str(changed["path"]) for changed in row.get("files") or ()),
        is_draft=bool(row.get("isDraft", False)),
        head_ref_name=str(row.get("headRefName") or ""),
        is_cross_repository=bool(row.get("isCrossRepository", False)),
    )


def _extract_file_paths(raw_files: Any) -> tuple[str, ...]:
    if not isinstance(raw_files, Sequence) or isinstance(raw_files, str | bytes):
        return ()
    paths: list[str] = []
    for item in raw_files:
        if isinstance(item, str) and item:
            paths.append(item)
        elif isinstance(item, Mapping):
            path = str(item.get("path") or item.get("filename") or "")
            if path:
                paths.append(path)
    return tuple(paths)


def _head_ref_name(row: Mapping[str, Any]) -> str:
    if "headRefName" in row:
        return str(row.get("headRefName") or "")
    head = row.get("head")
    return str(head.get("ref") or "") if isinstance(head, Mapping) else ""


def _is_cross_repository(row: Mapping[str, Any]) -> bool:
    if "isCrossRepository" in row:
        return bool(row.get("isCrossRepository"))
    head = row.get("head")
    base = row.get("base")
    if not isinstance(head, Mapping) or not isinstance(base, Mapping):
        return False
    head_repo, base_repo = head.get("repo"), base.get("repo")
    if not isinstance(head_repo, Mapping) or not isinstance(base_repo, Mapping):
        return False
    head_name, base_name = head_repo.get("full_name"), base_repo.get("full_name")
    return bool(head_name and base_name and head_name != base_name)


def _headed_pr_from_event_row(row: Any, files_by_pr: Mapping[str, Any]) -> HeadedPullRequest | None:
    if not isinstance(row, Mapping):
        return None
    number = row.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    body = str(row.get("body") or "")
    raw_files = files_by_pr.get(str(number))
    if raw_files is None:
        raw_files = row.get("files") or ()
    is_draft = bool(row.get("isDraft") if "isDraft" in row else row.get("draft", False))
    return HeadedPullRequest(
        number=number,
        card_id=card_id_from_body(number, body),
        body=body,
        comments=_comment_bodies(row),
        files=_extract_file_paths(raw_files),
        is_draft=is_draft,
        head_ref_name=_head_ref_name(row),
        is_cross_repository=_is_cross_repository(row),
    )


def _open_prs_from_event_hub(event_client: EventHubClient, repo: str | None) -> tuple[OpenPullRequest, ...] | None:
    try:
        payload = event_client.list_open_prs(repo=repo)
    except EventHubClientError:
        return None
    if not isinstance(payload, Mapping):
        return None
    rows = payload.get("prs")
    if not isinstance(rows, list):
        return None
    raw_files = payload.get("files_by_pr")
    files_by_pr = raw_files if isinstance(raw_files, Mapping) else {}
    mapped: list[OpenPullRequest] = []
    for row in rows:
        pr = _headed_pr_from_event_row(row, files_by_pr)
        if pr is None:
            return None
        mapped.append(pr)
    return tuple(mapped)


def _resolve_replacement_state(pr_data: Mapping[str, Any]) -> str | None:
    raw_state = pr_data.get("state")
    if isinstance(raw_state, str) and raw_state in STATE_BY_GH:
        return STATE_BY_GH[raw_state]
    lowered = str(raw_state or "").lower()
    if lowered == "open":
        return REPLACEMENT_OPEN
    if lowered == "merged":
        return REPLACEMENT_MERGED
    if lowered == "closed":
        return (
            REPLACEMENT_MERGED
            if bool(pr_data.get("merged") or pr_data.get("merged_at"))
            else REPLACEMENT_CLOSED_UNMERGED
        )
    return None


def _replacement_from_event_hub(
    event_client: EventHubClient,
    number: int,
    repo: str | None,
) -> ReplacementSnapshot | None:
    try:
        snapshot = event_client.get_pr(number, repo=repo)
    except EventHubClientError:
        return None
    if not isinstance(snapshot, Mapping):
        return None
    raw_pr = snapshot.get("pr")
    pr_data = raw_pr if isinstance(raw_pr, Mapping) else snapshot
    state = _resolve_replacement_state(pr_data)
    if state is None:
        return None
    comments = pr_data.get("comments") if "comments" in pr_data else snapshot.get("comments")
    if not isinstance(comments, list | tuple):
        return None
    merge_commit_obj = pr_data.get("mergeCommit")
    merge_commit_oid = merge_commit_obj.get("oid") if isinstance(merge_commit_obj, Mapping) else None
    merge_commit = str(merge_commit_oid or pr_data.get("merge_commit_sha") or "")
    url = str(pr_data.get("url") or pr_data.get("html_url") or "")
    return ReplacementSnapshot(
        state=state,
        url=url,
        merge_commit=merge_commit,
        closed_by=_closed_by(_comment_bodies({"comments": comments})),
    )


def _comment_bodies(payload: Mapping[str, Any]) -> tuple[str, ...]:
    raw_comments = payload.get("comments")
    if not isinstance(raw_comments, Sequence) or isinstance(raw_comments, str | bytes):
        return ()
    return tuple(str(comment.get("body") or "") for comment in raw_comments if isinstance(comment, Mapping))


def _closed_by(comments: tuple[str, ...]) -> int | None:
    for comment in comments:
        if match := CLOSED_BY_MARKER.search(comment):
            return int(match["number"])
    return None


def _require_success(completed: subprocess.CompletedProcess[str], action: str) -> subprocess.CompletedProcess[str]:
    if completed.returncode != 0:
        raise RuntimeError(f"{action} failed: {completed.stderr.strip()}")
    return completed


def _comment_on(gh: GhRunner, number: int, text: str) -> None:
    _require_success(gh(["pr", "comment", str(number), "--body", text]), f"gh pr comment {number}")


def _close(gh: GhRunner, number: int) -> None:
    _require_success(gh(["pr", "close", str(number)]), f"gh pr close {number}")


def _recorded_branch(branches: Mapping[int, str], number: int) -> str:
    branch = branches.get(number)
    if branch is None:
        raise RuntimeError(f"no branch recorded for pull request {number}")
    if not SAFE_BRANCH.fullmatch(branch):
        raise RuntimeError(f"unsafe branch name for pull request {number}: {branch!r}")
    return branch


def _prune(git: GhRunner, branches: Mapping[int, str], number: int) -> None:
    branch = _recorded_branch(branches, number)
    _require_success(git(["push", "origin", "--delete", branch]), f"git push origin --delete {branch}")
    listing = _require_success(git(["worktree", "list", "--porcelain"]), "git worktree list")
    for path in _worktree_paths_for_branch(listing.stdout, branch):
        _require_success(git(["worktree", "remove", path]), f"git worktree remove {path}")


def _worktree_blocks(porcelain: str) -> list[dict[str, str]]:
    blocks: list[dict[str, str]] = []
    for block in porcelain.strip().split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines() if line)
        if fields:
            blocks.append(fields)
    return blocks


def _worktree_paths_for_branch(porcelain: str, branch: str) -> tuple[str, ...]:
    # why: the first block is the main worktree git runs in, which git worktree remove refuses to remove
    linked = _worktree_blocks(porcelain)[1:]
    return tuple(block["worktree"] for block in linked if block.get("branch") == f"refs/heads/{branch}")
