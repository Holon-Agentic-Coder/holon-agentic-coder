from __future__ import annotations

import os
from itertools import chain

from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL
from sandbox_executor.ledger.merged import GitRunner, read_merged_rows, read_merged_rows_at_ref
from sandbox_executor.ledger.query import _ledger_revision
from sandbox_executor.naming import parse_stage_id
from sandbox_executor.plan_paths import is_row_of_plan, plan_branch_of
from sandbox_executor.ref_names import INTENT_SUFFIX, REF_PREFIX

_ORIGIN_REF_PREFIX = "refs/remotes/origin/"
_REF_NAMESPACES = (REF_PREFIX, _ORIGIN_REF_PREFIX)
_PLANS_LEDGER = "plans.jsonl"
_EXECUTION_KIND = "E"


def _named_refs(branches: tuple[str, ...]) -> list[str]:
    return [f"{namespace}{branch}" for branch in branches if branch for namespace in _REF_NAMESPACES]


def _is_execution_tip(refname: str, plan_prefix: str) -> bool:
    for namespace in _REF_NAMESPACES:
        tail = refname.removeprefix(f"{namespace}{plan_prefix}/")
        if tail != refname and tail.endswith(INTENT_SUFFIX):
            segment = tail.removesuffix(INTENT_SUFFIX)
            parsed = parse_stage_id(segment) if "/" not in segment else None
            return parsed is not None and parsed.kind == _EXECUTION_KIND
    return False


def _existing_refs(repo_dir: str, patterns: list[str], git: GitRunner) -> list[str] | None:
    try:
        res = git(["for-each-ref", "--format=%(refname)", *patterns], cwd=repo_dir, check=False)
    except OSError:
        return None
    if res.returncode != 0 or not isinstance(res.stdout, str):
        return None
    return res.stdout.splitlines()


def plan_revision_refs(
    repo_dir: str, plan_branch: str, execution_branch: str | None = None, *, git: GitRunner = run_git
) -> tuple[str, ...]:
    named = _named_refs((plan_branch, execution_branch or ""))
    plan_prefix = plan_branch_of(plan_branch)
    patterns = [*named, *(f"{namespace}{plan_prefix}/" for namespace in _REF_NAMESPACES)]
    existing = _existing_refs(repo_dir, patterns, git)
    if existing is None:
        return tuple(dict.fromkeys(named))
    return tuple(dict.fromkeys(ref for ref in existing if ref in named or _is_execution_tip(ref, plan_prefix)))


# why: execution-only widening rows are counted so a re-plan row never takes the revision of one of them
def next_plan_revision(
    repo_dir: str, plan_branch: str, execution_branch: str | None = None, *, git: GitRunner = run_git
) -> int:
    worktree_rows = read_merged_rows(os.path.join(repo_dir, LEDGER_DIR_REL, _PLANS_LEDGER))
    ref_rows = (
        row
        for ref in plan_revision_refs(repo_dir, plan_branch, execution_branch, git=git)
        for row in read_merged_rows_at_ref(repo_dir, ref, _PLANS_LEDGER, git=git)
    )
    revisions = [_ledger_revision(row) for row in chain(worktree_rows, ref_rows) if is_row_of_plan(row, plan_branch)]
    return max(revisions, default=0) + 1
