from __future__ import annotations

from collections.abc import Callable

from sandbox_executor.calibration_evaluated_sha import is_ledger_only_commit
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.ledger_commit import _first_parent_commits


def _only_ledger_commits_between(repo_dir: str, pr_head: str, local_head: str) -> bool:
    commits = _first_parent_commits(repo_dir, pr_head, local_head)
    return bool(commits) and all(is_ledger_only_commit(repo_dir, sha) for sha in commits)


class _PrHeadCiLookup:
    def __init__(
        self,
        read: Callable[[str], str | None],
        repo_dir: str,
        target: str = "",
        context: FlowContext | None = None,
    ) -> None:
        self._read = read
        self._repo_dir = repo_dir
        fallback = (context.execution_branch or context.intent_branch or "") if context is not None else ""
        self._target = target or fallback
        self._matched: dict[str, str] = {}

    def __call__(self, local_head: str) -> str | None:
        if local_head and self._matched.get(local_head) == local_head:
            return local_head
        pr_head = self._read(self._target)
        if not local_head or not pr_head:
            return pr_head
        if pr_head == local_head or _only_ledger_commits_between(self._repo_dir, pr_head, local_head):
            self._matched[local_head] = local_head
            return local_head
        return pr_head
