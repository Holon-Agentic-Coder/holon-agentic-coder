from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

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


def read_open_pull_requests(gh: GhRunner) -> tuple[OpenPullRequest, ...] | None:
    payload = _json_output(gh(["pr", "list", "--state", "open", "--limit", "200", "--json", OPEN_PULL_REQUEST_FIELDS]))
    if not isinstance(payload, list):
        return None
    return tuple(_pull_request_from_row(row) for row in payload)


def read_replacement(gh: GhRunner, number: int) -> ReplacementSnapshot | None:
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


def _comment_bodies(payload: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(str(comment.get("body") or "") for comment in payload.get("comments") or ())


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
