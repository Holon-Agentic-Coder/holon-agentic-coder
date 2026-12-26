from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.github.stage5_test_failure import check_log_failures
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.consolidated_verification import (
    _TARGETED_STEP,
    _ConsolidatedTreeVerdict,
    _frozen_env,
    _short_summary_env,
    _verify_targeted_tree,
)
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.streaming_drops import _DroppedPatch
from sandbox_executor.flow.review.streaming_patches import _try_apply_patch
from sandbox_executor.git import run_git
from sandbox_executor.resolver_result import bounded_output_tail

if TYPE_CHECKING:
    from sandbox_executor.flow.context import FlowContext

_CombinedVerifier = Callable[[str, tuple[str, ...]], _ConsolidatedTreeVerdict]
ALREADY_FAILING_REASON = "already failing before the round"


def reconcile_unlanded_patches(
    input_keys: Sequence[str],
    landed_keys: Sequence[str],
    existing_drops: Sequence[_DroppedPatch],
    finding_ids_by_key: Mapping[str, tuple[str, ...]],
    fallback_reason: str,
    fallback_detail: str,
    *,
    fallback_check: str = "",
) -> list[_DroppedPatch]:
    landed = set(landed_keys)
    recorded = {drop.issue_key for drop in existing_drops}
    reconciled = list(existing_drops)
    for key in input_keys:
        if key in landed or key in recorded:
            continue
        reconciled.append(
            _DroppedPatch(
                key,
                finding_ids_by_key.get(key, ()),
                fallback_reason,
                fallback_detail,
                check=fallback_check,
            )
        )
        recorded.add(key)
    return reconciled


def is_lint_verdict(verdict: _ConsolidatedTreeVerdict) -> bool:
    return not verdict.lint_passed and "lint" in (verdict.step or "").lower()


def failed_test_ids(verdict: _ConsolidatedTreeVerdict) -> tuple[str, ...]:
    if (verdict.lint_passed and verdict.tests_passed) or is_lint_verdict(verdict):
        return ()
    ids, _text = check_log_failures(verdict.output_tail or "")
    return ids


def has_unreadable_test_failure(verdict: _ConsolidatedTreeVerdict) -> bool:
    if verdict.lint_passed and verdict.tests_passed:
        return False
    return not is_lint_verdict(verdict) and not failed_test_ids(verdict)


def _merge_extra_rerun(
    verdict: _ConsolidatedTreeVerdict, extra_tail: str, extra_seconds: float
) -> _ConsolidatedTreeVerdict:
    total_seconds = (verdict.test_seconds or 0.0) + extra_seconds
    mode = verdict.test_mode or "targeted"
    if verdict.tests_passed:
        return _ConsolidatedTreeVerdict(
            False, False, _TARGETED_STEP, extra_tail, tests_measured=True, test_mode=mode, test_seconds=total_seconds
        )
    merged = bounded_output_tail(f"{verdict.output_tail}\n{extra_tail}".strip())
    return _ConsolidatedTreeVerdict(
        False,
        False,
        verdict.step or _TARGETED_STEP,
        merged,
        tests_measured=True,
        test_mode=mode,
        test_seconds=total_seconds,
    )


def _combined_tree_verifier(context: FlowContext, issues: Sequence[Any]) -> _CombinedVerifier:
    named = sorted({row.path for issue in issues for row in issue.findings if row.path})
    target_branch = str(context.intent_data.get("target_branch") or "main")

    def verify_combined(worktree: str, extra_ids: tuple[str, ...]) -> _ConsolidatedTreeVerdict:
        changed = sorted(local_tests.changed_paths_since_merge_base(worktree, target_branch) or ())
        verdict = _verify_targeted_tree(
            lambda tree: local_tests.run_measurement(tree, targeted=(changed, named)),
            worktree,
        )
        if is_lint_verdict(verdict) or not extra_ids:
            return verdict
        env = _short_summary_env(_frozen_env(worktree))
        rerun = local_tests.run_failing_ids(extra_ids, env, worktree)
        if rerun.passed:
            return verdict
        return _merge_extra_rerun(verdict, bounded_output_tail(rerun.output), rerun.seconds)

    return verify_combined


def restore_clean_snapshot(worktree: str, expected: str, snapshot: str) -> None:
    run_git(["reset", "--hard", expected], cwd=worktree)
    run_git(["read-tree", "--reset", "-u", snapshot], cwd=worktree)
    run_git(["clean", "-fd"], cwd=worktree, check=False)


def build_subset_snapshot(
    worktree: str,
    expected: str,
    patches: Sequence[tuple[str, str]],
    finding_ids_by_key: Mapping[str, tuple[str, ...]],
) -> tuple[str, list[tuple[str, str]], list[_DroppedPatch]]:
    run_git(["reset", "--hard", expected], cwd=worktree)
    run_git(["clean", "-fd"], cwd=worktree, check=False)
    snapshot = run_git(["rev-parse", "HEAD^{tree}"], cwd=worktree).stdout.strip()
    kept: list[tuple[str, str]] = []
    drops: list[_DroppedPatch] = []
    for key, text in patches:
        new_snapshot, paths = _try_apply_patch(worktree, text, snapshot)
        if new_snapshot is None:
            drops.append(_DroppedPatch(key, finding_ids_by_key.get(key, ()), "conflict", ", ".join(paths), paths=paths))
            continue
        snapshot = new_snapshot
        kept.append((key, text))
    return snapshot, kept, drops


@dataclass(frozen=True)
class _IsolationContext:
    worktree: str
    expected: str
    finding_ids_by_key: Mapping[str, tuple[str, ...]]
    combined_verify: _CombinedVerifier
    message_for: Callable[[tuple[str, ...]], str]
    base_failed_ids: frozenset[str]


def verify_subset_tree(
    iso: _IsolationContext,
    patches: Sequence[tuple[str, str]],
    extra_ids: set[str],
) -> tuple[_ConsolidatedTreeVerdict | None, str, list[tuple[str, str]], list[_DroppedPatch]]:
    snapshot, kept, conflict_drops = build_subset_snapshot(iso.worktree, iso.expected, patches, iso.finding_ids_by_key)
    if not kept:
        return None, snapshot, kept, conflict_drops
    keys = tuple(key for key, _ in kept)
    run_git(["commit", "-m", iso.message_for(keys)], cwd=iso.worktree, env=_review_git_env(os.environ))
    verdict = iso.combined_verify(iso.worktree, tuple(sorted(extra_ids)))
    restore_clean_snapshot(iso.worktree, iso.expected, snapshot)
    return verdict, snapshot, kept, conflict_drops


def _verdict_improved(previous: _ConsolidatedTreeVerdict, candidate: _ConsolidatedTreeVerdict) -> bool:
    if candidate.lint_passed and candidate.tests_passed:
        return True
    if is_lint_verdict(previous) and not is_lint_verdict(candidate):
        return True
    prev_ids = set(failed_test_ids(previous))
    cand_ids = set(failed_test_ids(candidate))
    return bool(prev_ids and cand_ids and cand_ids < prev_ids)


def _failure_drop_detail(verdict: _ConsolidatedTreeVerdict, base_failed_ids: frozenset[str]) -> str:
    ids = set(failed_test_ids(verdict))
    if not is_lint_verdict(verdict) and ids and ids <= base_failed_ids:
        return ALREADY_FAILING_REASON
    return verdict.output_tail


def _drop_all_remaining(
    iso: _IsolationContext,
    remaining: Sequence[tuple[str, str]],
    verdict: _ConsolidatedTreeVerdict,
    drops: list[_DroppedPatch],
) -> None:
    detail = _failure_drop_detail(verdict, iso.base_failed_ids)
    for key, _text in remaining:
        drops.append(
            _DroppedPatch(key, iso.finding_ids_by_key.get(key, ()), "failed_verification", detail, check=verdict.step)
        )


def isolate_combined_culprits(
    iso: _IsolationContext,
    accepted: Sequence[tuple[str, str]],
    initial_combined: _ConsolidatedTreeVerdict,
    extra_ids: set[str],
) -> tuple[list[tuple[str, str]], str, list[_DroppedPatch], _ConsolidatedTreeVerdict | None]:
    remaining = list(accepted)
    current = initial_combined
    drops: list[_DroppedPatch] = []
    budget = len(remaining)
    if has_unreadable_test_failure(current):
        _drop_all_remaining(iso, remaining, current, drops)
        return [], "", drops, None
    extra_ids.update(failed_test_ids(current))
    while len(remaining) >= 2 and budget > 0:
        culprit_idx: int | None = None
        next_state: tuple[_ConsolidatedTreeVerdict, str, list[tuple[str, str]]] | None = None
        for idx in range(len(remaining) - 1, -1, -1):
            if budget <= 0:
                break
            budget -= 1
            candidate = remaining[:idx] + remaining[idx + 1 :]
            verdict, snap, kept, _c_drops = verify_subset_tree(iso, candidate, extra_ids)
            if verdict is None or has_unreadable_test_failure(verdict):
                continue
            extra_ids.update(failed_test_ids(verdict))
            if _verdict_improved(current, verdict):
                culprit_idx = idx
                next_state = (verdict, snap, kept)
                break
        if culprit_idx is None or next_state is None:
            break
        culprit_key, _ = remaining[culprit_idx]
        drops.append(
            _DroppedPatch(
                culprit_key,
                iso.finding_ids_by_key.get(culprit_key, ()),
                "failed_verification",
                current.output_tail,
                check=current.step,
            )
        )
        current, snap, remaining = next_state
        if current.lint_passed and current.tests_passed:
            return remaining, snap, drops, current
    _drop_all_remaining(iso, remaining, current, drops)
    return [], "", drops, None
