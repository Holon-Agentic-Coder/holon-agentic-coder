from __future__ import annotations

import dataclasses
import os

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.ledger_commit import _is_ancestor, _verified_rev
from sandbox_executor.flow.review.rejected_patch_host import _persist_rejected_patch
from sandbox_executor.flow.review.resolver import (
    ResolverOutcome,
    ReviewTarget,
    _resolver_historical_plan_refusal,
    _resolver_touch_set_refusal,
)
from sandbox_executor.git import run_git
from sandbox_executor.review_paths import REJECTED_DIR


def _scope_refusal(context: FlowContext, target: ReviewTarget, reviewed: str, refused: str) -> str | None:
    return _resolver_touch_set_refusal(context, reviewed, refused) or _resolver_historical_plan_refusal(
        context, target, reviewed, refused
    )


def _tracked_tree_is_clean(repo: str) -> bool:
    res = run_git(["status", "--porcelain", "--untracked-files=no"], cwd=repo, check=False)
    return res.returncode == 0 and not (res.stdout or "").strip()


def _is_rollback_candidate(context: FlowContext, target: ReviewTarget, outcome: ResolverOutcome) -> bool:
    reviewed, refused, repo = target.head_sha, outcome.head_sha, context.repo_dir
    if outcome.pushed or not outcome.error or not reviewed or not refused or reviewed == refused:
        return False
    if _verified_rev(repo, "HEAD") != refused or not _is_ancestor(repo, reviewed, refused):
        return False
    return _tracked_tree_is_clean(repo) and _scope_refusal(context, target, reviewed, refused) is not None


def _save_refused_patch(context: FlowContext, iteration: int, reviewed: str, refused: str) -> str | None:
    repo = context.repo_dir
    diff = run_git(["diff", "--binary", reviewed, refused], cwd=repo, check=False)
    patch_text = diff.stdout or ""
    if diff.returncode != 0 or not patch_text.strip():
        return None
    patch_name = f"iter-{iteration}-{refused[:12]}-out-of-scope.patch"
    path = _persist_rejected_patch(repo, iteration, os.path.join(REJECTED_DIR, patch_name), patch_text)
    return path if path and os.path.isfile(os.path.join(repo, path)) else None


def _roll_back_refused_resolver_head(
    context: FlowContext, target: ReviewTarget, iteration: int, outcome: ResolverOutcome
) -> ResolverOutcome:
    if not _is_rollback_candidate(context, target, outcome):
        return outcome
    reviewed, refused = target.head_sha, outcome.head_sha
    patch_path = _save_refused_patch(context, iteration, reviewed, refused)
    # why: --keep refuses to reset over a local edit instead of discarding it.
    reset_ok = (
        bool(patch_path)
        and run_git(["reset", "-q", "--keep", reviewed], cwd=context.repo_dir, check=False).returncode == 0
    )
    if not reset_ok:
        context.log(f"[Review Loop] Scope guard: could not roll back refused resolver head {refused[:12]}.")
        return outcome
    note = f"refused resolver commit(s) {reviewed[:12]}..{refused[:12]} rolled back, patch saved at {patch_path}"
    context.log(f"[Review Loop] Scope guard: {note}.")
    return dataclasses.replace(outcome, error=f"{outcome.error}; {note}")
