from __future__ import annotations

import os
from collections.abc import Callable

from sandbox_executor.calibration_evaluated_sha import is_ledger_only_commit
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.ledger_commit import _first_parent_commits


def _is_ledger_only_ahead(repo_dir: str, pr_head_sha: str, local_head: str) -> bool:
    if not os.path.isdir(repo_dir):
        return False
    commits = _first_parent_commits(repo_dir, pr_head_sha, local_head)
    return bool(commits) and all(is_ledger_only_commit(repo_dir, sha) for sha in commits)


def _pr_head_covers_local(repo_dir: str, pr_head_sha: str | None, local_head: str) -> bool:
    if not pr_head_sha or not local_head:
        return False
    if pr_head_sha == local_head:
        return True
    return _is_ledger_only_ahead(repo_dir, pr_head_sha, local_head)


class _PullRequestHeadCi:
    def __init__(self, read: Callable[[str], str | None], target: str, repo_dir: str) -> None:
        self._read = read
        self._target = target
        self._repo_dir = repo_dir
        self._matched: dict[str, str] = {}

    def __call__(self, local_head: str) -> str | None:
        if local_head and self._matched.get(local_head) == local_head:
            return local_head
        sha = self._read(self._target)
        # why: only a lookup covering local_head is cached, so stale or failed lookups retry.
        if local_head and _pr_head_covers_local(self._repo_dir, sha, local_head):
            self._matched[local_head] = local_head
            return local_head
        return sha


def _pull_request_head_lookup(
    repo_dir: str, read: Callable[[str], str | None], target: str, context: FlowContext
) -> _PullRequestHeadCi:
    branch = target or context.execution_branch or context.intent_branch or ""
    return _PullRequestHeadCi(read, branch, repo_dir)
