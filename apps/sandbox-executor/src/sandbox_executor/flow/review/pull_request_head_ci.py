from __future__ import annotations

from collections.abc import Callable

from sandbox_executor.calibration_evaluated_sha import is_ledger_only_commit
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.ledger_commit import _first_parent_commits, _is_ancestor, _verified_rev


def _only_ledger_commits_between(repo_dir: str, pr_head: str, local_head: str) -> bool:
    commits = _first_parent_commits(repo_dir, pr_head, local_head)
    return bool(commits) and all(is_ledger_only_commit(repo_dir, sha) for sha in commits)


def _is_pushed_past_pr_head(repo_dir: str, branch: str, pr_head: str) -> bool:
    if not branch:
        return False
    origin_sha = _verified_rev(repo_dir, f"refs/remotes/origin/{branch}")
    # why: when origin already moved past pr_head, the PR head read is stale behind origin rather than local-only.
    return bool(origin_sha) and origin_sha != pr_head and _is_ancestor(repo_dir, pr_head, origin_sha)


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
        self._branch = (context.execution_branch or context.intent_branch or "") if context is not None else ""
        self._target = target or self._branch
        self._matched: dict[str, str] = {}

    def __call__(self, local_head: str) -> str | None:
        if local_head and self._matched.get(local_head) == local_head:
            return local_head
        pr_head = self._read(self._target)
        if not local_head or not pr_head:
            return pr_head
        if pr_head == local_head or (
            not _is_pushed_past_pr_head(self._repo_dir, self._branch or self._target, pr_head)
            and _only_ledger_commits_between(self._repo_dir, pr_head, local_head)
        ):
            self._matched[local_head] = local_head
            return local_head
        return pr_head
