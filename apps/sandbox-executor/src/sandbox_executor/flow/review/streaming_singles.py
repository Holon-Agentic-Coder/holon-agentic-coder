from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict, _verify_targeted_tree
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.streaming_drops import _DroppedPatch, _format_drop_reason
from sandbox_executor.flow.review.streaming_patches import _try_apply_patch
from sandbox_executor.git import run_git

if TYPE_CHECKING:
    from sandbox_executor.flow.context import FlowContext

_SingleVerifier = Callable[[str, str], _ConsolidatedTreeVerdict]


@dataclass(frozen=True)
class _SingleTryContext:
    worktree: str
    expected: str
    finding_ids_by_key: Mapping[str, tuple[str, ...]]
    single_verify: _SingleVerifier
    message_for: Callable[[tuple[str, ...]], str]


def _single_patch_verifier(context: FlowContext, issues: Sequence[Any]) -> _SingleVerifier:
    by_key = {issue.issue_key: issue for issue in issues}
    target_branch = str(context.intent_data.get("target_branch") or "main")

    def verify_one(key: str, worktree: str) -> _ConsolidatedTreeVerdict:
        issue = by_key.get(key)
        named = sorted({row.path for row in (issue.findings if issue else ()) if row.path})
        changed = sorted(local_tests.changed_paths_since_merge_base(worktree, target_branch) or ())
        # why: single-patch fallback always runs lint and targeted affected tests, never the complete suite.
        return _verify_targeted_tree(
            lambda tree: local_tests.run_measurement(tree, targeted=(changed, named)),
            worktree,
        )

    return verify_one


def _merged_single_verdict(verdicts: Sequence[_ConsolidatedTreeVerdict]) -> _ConsolidatedTreeVerdict:
    last = verdicts[-1]
    measured = any(v.tests_measured for v in verdicts)
    seconds = [v.test_seconds for v in verdicts if v.test_seconds is not None]
    mode = next((v.test_mode for v in reversed(verdicts) if v.test_mode), last.test_mode)
    return _ConsolidatedTreeVerdict(
        True, True, tests_measured=measured, test_mode=mode, test_seconds=sum(seconds) if seconds else None
    )


def _restore_snapshot(worktree: str, expected: str, snapshot: str) -> None:
    run_git(["reset", "--hard", expected], cwd=worktree)
    run_git(["read-tree", "--reset", "-u", snapshot], cwd=worktree)
    run_git(["clean", "-fd"], cwd=worktree, check=False)


def _try_patches_singly(
    ctx: _SingleTryContext,
    applied_patches: Sequence[tuple[str, str]],
) -> tuple[str, tuple[str, ...], tuple[_DroppedPatch, ...], str | None, _ConsolidatedTreeVerdict | None]:
    run_git(["reset", "--hard", ctx.expected], cwd=ctx.worktree)
    run_git(["clean", "-fd"], cwd=ctx.worktree, check=False)
    accepted_keys: list[str] = []
    accepted_verdicts: list[_ConsolidatedTreeVerdict] = []
    accepted_snapshot = run_git(["rev-parse", "HEAD^{tree}"], cwd=ctx.worktree).stdout.strip()
    drops: list[_DroppedPatch] = []
    last_failure: str | None = None
    for key, text in applied_patches:
        fids = ctx.finding_ids_by_key.get(key, ())
        new_snapshot, paths = _try_apply_patch(ctx.worktree, text, accepted_snapshot)
        if new_snapshot is None:
            drop = _DroppedPatch(key, fids, "conflict", ", ".join(paths), paths=paths)
            drops.append(drop)
            last_failure = _format_drop_reason(drop)
            continue
        msg = ctx.message_for((*accepted_keys, key))
        run_git(["commit", "-m", msg], cwd=ctx.worktree, env=_review_git_env(os.environ))
        verdict = ctx.single_verify(key, ctx.worktree)
        if verdict.lint_passed and verdict.tests_passed:
            accepted_keys.append(key)
            accepted_verdicts.append(verdict)
            accepted_snapshot = new_snapshot
            run_git(["reset", "--soft", ctx.expected], cwd=ctx.worktree)
        else:
            drops.append(_DroppedPatch(key, fids, "failed_verification", verdict.output_tail, check=verdict.step))
            last_failure = f"{verdict.step} failed on single patch {key}: {verdict.output_tail}"
            _restore_snapshot(ctx.worktree, ctx.expected, accepted_snapshot)
    if not accepted_keys:
        return ctx.expected, (), tuple(drops), last_failure or "all single-patch tries failed verification", None
    run_git(["read-tree", "--reset", "-u", accepted_snapshot], cwd=ctx.worktree)
    run_git(["commit", "-m", ctx.message_for(tuple(accepted_keys))], cwd=ctx.worktree, env=_review_git_env(os.environ))
    new_sha = run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=ctx.worktree).stdout.strip()
    return new_sha, tuple(accepted_keys), tuple(drops), None, _merged_single_verdict(accepted_verdicts)
