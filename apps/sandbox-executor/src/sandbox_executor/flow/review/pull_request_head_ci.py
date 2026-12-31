from __future__ import annotations

from collections.abc import Callable

from sandbox_executor.calibration_evaluated_sha import is_ledger_only_commit
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.ledger_commit import _first_parent_commits


def _pr_head_covers_local_head(repo_dir: str, pr_head: str | None, local_head: str) -> bool:
    if not pr_head or not local_head:
        return False
    if pr_head == local_head:
        return True
    commits = _first_parent_commits(repo_dir, pr_head, local_head)
    return bool(commits) and all(is_ledger_only_commit(repo_dir, sha) for sha in commits)


class _PrHeadCiLookup:
    def __init__(self, repo_dir: str, read: Callable[[str], str | None], target: str) -> None:
        self._repo_dir = repo_dir
        self._read = read
        self._target = target
        self._matched: dict[str, str] = {}

    def __call__(self, local_head: str) -> str | None:
        if local_head and local_head in self._matched:
            return self._matched[local_head]
        sha = self._read(self._target)
        if local_head and _pr_head_covers_local_head(self._repo_dir, sha, local_head):
            self._matched[local_head] = local_head
            return local_head
        return sha


def _pr_head_ci_lookup(
    repo_dir: str, read: Callable[[str], str | None], target: str, context: FlowContext
) -> _PrHeadCiLookup:
    resolved_target = target or context.execution_branch or context.intent_branch or ""
    return _PrHeadCiLookup(repo_dir, read, resolved_target)
