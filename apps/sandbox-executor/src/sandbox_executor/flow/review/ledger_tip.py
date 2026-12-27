from __future__ import annotations

import dataclasses
import os

from sandbox_executor.calibration_evaluated_sha import is_ledger_only_commit
from sandbox_executor.flow.review.ledger_commit import (
    _advance_past_ledger_commit,
    _first_parent_commits,
    _LedgerCommit,
    _verified_rev,
)
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.review_target import ReviewTarget


def _ledger_only_tip(repo_dir: str, branch: str, head_sha: str) -> str:
    if not branch or not head_sha or not os.path.exists(os.path.join(repo_dir, ".git")):
        return ""
    tip = _verified_rev(repo_dir, f"refs/heads/{branch}")
    if not tip or tip == head_sha:
        return ""
    commits = _first_parent_commits(repo_dir, head_sha, tip)
    return tip if commits and all(is_ledger_only_commit(repo_dir, sha) for sha in commits) else ""


# why: a stage exit can leave its ledger commit unpushed, so a resume resolves the older origin head while the local tip
# why: is ahead; a resolver worktree made at that older head is refused in every round until the head follows the tip.
def _follow_ledger_tip(rt: _LoopRuntime, state: _ReviewLoopState) -> None:
    target = state.resolved_target
    if target is None or rt.effective_dry_run:
        return
    tip = _ledger_only_tip(rt.context.target_worktree, target.head_branch, target.head_sha)
    if not tip:
        return
    rt.context.log(f"[Review Loop] Review head {target.head_sha[:8]} follows the ledger-only commits up to {tip[:8]}.")
    if state.prev_head_sha == target.head_sha:
        state.prev_head_sha = tip
    state.resolved_target = dataclasses.replace(target, head_sha=tip)
    rt.test_gate.advance_ledger_head(target.head_sha, tip)


def _followed_target(rt: _LoopRuntime, state: _ReviewLoopState, target: ReviewTarget) -> ReviewTarget:
    _follow_ledger_tip(rt, state)
    return state.resolved_target or target


def _follow_ledger_commit(rt: _LoopRuntime, state: _ReviewLoopState, commit: _LedgerCommit | None) -> None:
    if commit is None:
        return
    state.resolved_target, state.prev_head_sha = _advance_past_ledger_commit(
        state.resolved_target, state.prev_head_sha, commit
    )
    rt.test_gate.advance_ledger_head(commit.parent, commit.sha)
    _follow_ledger_tip(rt, state)
