from __future__ import annotations

import os
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sandbox_executor.flow.github.stage5_test_failure import (
    _failed_test_ids_from_output,
    _run_targeted_selection,
    _select_targeted_tests,
)
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.streaming_drops import _DroppedPatch, _format_drop_reason
from sandbox_executor.flow.review.streaming_landing import (
    _ALREADY_FAILING_REASON,
    _build_subset_snapshot,
    _collect_unit_test_ids,
    _CombinedTreeVerifier,
    _CombinedVerifier,
    _failed_test_ids,
    _failing_ids_incomplete,
    _has_unreadable_test_failure,
    _is_lint_verdict,
    _measure_lint_and_targeted,
    _not_found_rerun_ids,
    _reported_failure_count,
    _restore_clean_snapshot,
    _tree_run_context,
    _verdict_improved,
    _verdict_lint_failed,
)
from sandbox_executor.flow.review.streaming_patches import _COLLECT_ERROR_RE, _patch_diff_paths, _try_apply_patch
from sandbox_executor.git import run_git


@dataclass(frozen=True)
class _IsolationContext:
    worktree: str
    expected: str
    finding_ids_by_key: Mapping[str, tuple[str, ...]]
    combined_verify: _CombinedVerifier
    message_for: Callable[[tuple[str, ...]], str]
    base_failed_ids: frozenset[str]
    base_lint_failed: bool = False
    buildup_available: bool = False


@dataclass(frozen=True)
class _BaseBuildupState:
    lint_failed: bool
    tests_passed: bool
    failed_ids: frozenset[str]
    ids_complete: bool


def _fixed_round_selection(
    worktree: str,
    applied_patches: Sequence[tuple[str, str]],
    named: Sequence[str],
    target_branch: str,
) -> tuple[str, ...]:
    fix = set(named).union(*(_patch_diff_paths(patch_text) for _key, patch_text in applied_patches))
    union = fix.union(local_tests.changed_paths_since_merge_base(worktree, target_branch) or ())
    # why: asked with named paths, a branch over the test file cap narrows to a named test file and leaves the fix out.
    selected = _select_targeted_tests(worktree, union, []) or _select_targeted_tests(worktree, fix, [])
    return tuple(sorted(selected))


def _single_try_files(
    worktree: str, applied_patches: Sequence[tuple[str, str]], verifier: _CombinedVerifier | None
) -> set[str]:
    if not isinstance(verifier, _CombinedTreeVerifier):
        return set()
    selections = (
        _fixed_round_selection(worktree, (patch,), verifier.named_by_key.get(patch[0], ()), verifier.target_branch)
        for patch in applied_patches
    )
    return {path for selection in selections for path in selection}


def _existing_selection(worktree: str, fixed_files: Sequence[str]) -> tuple[str, ...]:
    root = os.path.realpath(worktree)
    return tuple(path for path in fixed_files if os.path.isfile(os.path.join(root, path)))


def _verify_fixed_selection(
    worktree: str, fixed_files: Sequence[str], extra_ids: Sequence[str] = ()
) -> _ConsolidatedTreeVerdict:
    existing = _existing_selection(worktree, fixed_files)
    return _measure_lint_and_targeted(
        lambda tree: _run_targeted_selection(tree, existing, local_tests.ShortSummaryRunner()), worktree, extra_ids
    )


def _complete_failed_ids_for_selection(worktree: str, existing_files: Sequence[str]) -> tuple[frozenset[str], bool]:
    if not existing_files:
        return frozenset(), True
    col = _collect_unit_test_ids(worktree, existing_files)
    if col.unattributed_unreadable or col.unreadable_files or col.errored_files or col.collection_error_output:
        return frozenset(), False
    listed_ids = tuple(sorted(col.collected))
    if not listed_ids:
        return frozenset(), False
    root, env = _tree_run_context(worktree)
    rerun = local_tests.run_failing_ids(listed_ids, env, root)
    if not rerun.ran or _not_found_rerun_ids(rerun.output, root) or _COLLECT_ERROR_RE.search(rerun.output):
        return frozenset(), False
    if rerun.passed:
        return frozenset(), True
    # why: RerunResult.failing_ids stops at 50; read the complete RerunResult.output instead.
    ids = tuple(_failed_test_ids_from_output(rerun.output))
    reported = _reported_failure_count(rerun.output)
    return frozenset(ids), bool(ids) and (reported == 0 or len(ids) >= reported)


def _accepted_step_state(
    worktree: str,
    fixed_files: Sequence[str],
    step_verdict: _ConsolidatedTreeVerdict,
    reference: _BaseBuildupState,
) -> _BaseBuildupState | None:
    lint_failed = _verdict_lint_failed(step_verdict)
    if lint_failed and not reference.lint_failed:
        return None
    if step_verdict.tests_passed:
        return _BaseBuildupState(lint_failed, True, frozenset(), True)
    if reference.tests_passed or not reference.ids_complete:
        return None
    step_ids, step_complete = _complete_failed_ids_for_selection(worktree, _existing_selection(worktree, fixed_files))
    if not step_complete or not step_ids <= reference.failed_ids:
        return None
    return replace(reference, lint_failed=lint_failed, failed_ids=step_ids)


def _base_buildup_state(
    worktree: str,
    expected: str,
    base_snapshot: str,
    fixed_files: Sequence[str],
) -> _BaseBuildupState:
    _restore_clean_snapshot(worktree, expected, base_snapshot)
    base_verdict = _verify_fixed_selection(worktree, fixed_files)
    _restore_clean_snapshot(worktree, expected, base_snapshot)
    lint_failed = _verdict_lint_failed(base_verdict)
    if base_verdict.tests_passed:
        return _BaseBuildupState(lint_failed, True, frozenset(), True)
    failed_ids, ids_complete = _complete_failed_ids_for_selection(worktree, _existing_selection(worktree, fixed_files))
    _restore_clean_snapshot(worktree, expected, base_snapshot)
    # why: a test file that does not import at the base leaves the list incomplete, yet its failure is still known.
    known_ids = failed_ids if ids_complete else failed_ids | set(_failed_test_ids(base_verdict))
    return _BaseBuildupState(lint_failed, False, known_ids, ids_complete)


def _final_buildup_drop_detail(
    worktree: str, fixed_files: Sequence[str], verdict: _ConsolidatedTreeVerdict, base: _BaseBuildupState
) -> str:
    if _is_lint_verdict(verdict) and base.lint_failed:
        return _ALREADY_FAILING_REASON
    if not verdict.tests_passed and not _is_lint_verdict(verdict) and base.ids_complete:
        lint_ok = not _verdict_lint_failed(verdict) or base.lint_failed
        if _failing_ids_incomplete(verdict):
            full_ids, complete = _complete_failed_ids_for_selection(
                worktree, _existing_selection(worktree, fixed_files)
            )
            if complete and full_ids and full_ids <= base.failed_ids and lint_ok:
                return _ALREADY_FAILING_REASON
        elif (ids := set(_failed_test_ids(verdict))) and ids <= base.failed_ids and lint_ok:
            return _ALREADY_FAILING_REASON
    return verdict.output_tail


def _build_up_patches(
    ctx: Any,
    applied_patches: Sequence[tuple[str, str]],
    base_snapshot: str,
    selected_files: tuple[str, ...],
    earlier_failed_ids: Collection[str],
) -> tuple[str, tuple[str, ...], tuple[_DroppedPatch, ...], str | None, _ConsolidatedTreeVerdict | None]:
    # why: a file that failed earlier in the round can lie outside the selection, and a step must prove it passes.
    fixed_files = tuple(sorted({*selected_files, *(tid.split("::", 1)[0] for tid in earlier_failed_ids)}))
    base = _base_buildup_state(ctx.worktree, ctx.expected, base_snapshot, fixed_files)
    # why: a later patch must not break again what a kept one repaired; the final drop reason needs the untouched base.
    reference = base
    kept: list[tuple[str, str]] = []
    drops: list[_DroppedPatch] = []
    current_snapshot = base_snapshot
    last_failure: str | None = None
    for key, text in applied_patches:
        fids = ctx.finding_ids_by_key.get(key, ())
        _restore_clean_snapshot(ctx.worktree, ctx.expected, current_snapshot)
        new_snapshot, paths = _try_apply_patch(ctx.worktree, text, current_snapshot)
        if new_snapshot is None:
            drop = _DroppedPatch(key, fids, "conflict", ", ".join(paths), paths=paths)
            drops.append(drop)
            last_failure = _format_drop_reason(drop)
            continue
        msg_keys = (*[k for k, _ in kept], key)
        run_git(["commit", "-m", ctx.message_for(msg_keys)], cwd=ctx.worktree, env=_review_git_env(os.environ))
        step_verdict = _verify_fixed_selection(ctx.worktree, fixed_files)
        accepted_state = _accepted_step_state(ctx.worktree, fixed_files, step_verdict, reference)
        if accepted_state is not None:
            kept.append((key, text))
            current_snapshot = new_snapshot
            reference = accepted_state
        else:
            detail = _failure_drop_detail(step_verdict, reference.failed_ids, reference.lint_failed)
            drops.append(_DroppedPatch(key, fids, "failed_verification", detail, check=step_verdict.step))
            last_failure = f"{step_verdict.step} failed on single patch {key}: {step_verdict.output_tail}"
        _restore_clean_snapshot(ctx.worktree, ctx.expected, current_snapshot)
    return _finalize_buildup(ctx, kept, drops, (base_snapshot, current_snapshot, fixed_files, base, last_failure))


def _finalize_buildup(
    ctx: Any,
    kept: list[tuple[str, str]],
    drops: list[_DroppedPatch],
    state: tuple[str, str, tuple[str, ...], _BaseBuildupState, str | None],
) -> tuple[str, tuple[str, ...], tuple[_DroppedPatch, ...], str | None, _ConsolidatedTreeVerdict | None]:
    base_snapshot, current_snapshot, fixed_files, base, last_failure = state
    first_err = (
        f"{ctx.initial_verdict.step} failed on the consolidated tree: {ctx.initial_verdict.output_tail}"
        if ctx.initial_verdict is not None
        else (last_failure or "all single-patch tries failed verification")
    )
    if not kept:
        return ctx.expected, (), tuple(drops), first_err, None
    keys = tuple(key for key, _ in kept)
    _restore_clean_snapshot(ctx.worktree, ctx.expected, current_snapshot)
    run_git(["commit", "-m", ctx.message_for(keys)], cwd=ctx.worktree, env=_review_git_env(os.environ))
    final_verdict = _verify_fixed_selection(ctx.worktree, fixed_files)
    if final_verdict.lint_passed and final_verdict.tests_passed:
        _restore_clean_snapshot(ctx.worktree, ctx.expected, current_snapshot)
        run_git(["commit", "-m", ctx.message_for(keys)], cwd=ctx.worktree, env=_review_git_env(os.environ))
        new_sha = run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=ctx.worktree).stdout.strip()
        return new_sha, keys, tuple(drops), None, final_verdict
    detail = _final_buildup_drop_detail(ctx.worktree, fixed_files, final_verdict, base)
    _restore_clean_snapshot(ctx.worktree, ctx.expected, base_snapshot)
    for key, _text in kept:
        drops.append(
            _DroppedPatch(
                key, ctx.finding_ids_by_key.get(key, ()), "failed_verification", detail, check=final_verdict.step
            )
        )
    return ctx.expected, (), tuple(drops), first_err, None


def _verify_subset_tree(
    iso: _IsolationContext, patches: Sequence[tuple[str, str]], extra_ids: set[str]
) -> tuple[_ConsolidatedTreeVerdict | None, str, list[tuple[str, str]], list[_DroppedPatch]]:
    snapshot, kept, conflict_drops = _build_subset_snapshot(iso.worktree, iso.expected, patches, iso.finding_ids_by_key)
    if not kept:
        return None, snapshot, kept, conflict_drops
    keys = tuple(key for key, _ in kept)
    run_git(["commit", "-m", iso.message_for(keys)], cwd=iso.worktree, env=_review_git_env(os.environ))
    verdict = iso.combined_verify(iso.worktree, tuple(sorted(extra_ids)))
    _restore_clean_snapshot(iso.worktree, iso.expected, snapshot)
    return verdict, snapshot, kept, conflict_drops


def _failure_drop_detail(
    verdict: _ConsolidatedTreeVerdict, base_failed_ids: frozenset[str], base_lint_failed: bool = False
) -> str:
    if _is_lint_verdict(verdict) and base_lint_failed:
        return _ALREADY_FAILING_REASON
    ids = set(_failed_test_ids(verdict))
    only_base = (
        not _is_lint_verdict(verdict) and not _failing_ids_incomplete(verdict) and ids and ids <= base_failed_ids
    )
    if only_base and (not _verdict_lint_failed(verdict) or base_lint_failed):
        return _ALREADY_FAILING_REASON
    return verdict.output_tail


def _drop_all_remaining(
    iso: _IsolationContext,
    remaining: Sequence[tuple[str, str]],
    verdict: _ConsolidatedTreeVerdict,
    drops: list[_DroppedPatch],
) -> None:
    detail = _failure_drop_detail(verdict, iso.base_failed_ids, iso.base_lint_failed)
    for key, _text in remaining:
        drops.append(
            _DroppedPatch(key, iso.finding_ids_by_key.get(key, ()), "failed_verification", detail, check=verdict.step)
        )


def _try_leave_one_out(
    iso: _IsolationContext,
    remaining: list[tuple[str, str]],
    key: str,
    current: _ConsolidatedTreeVerdict,
    extra_ids: set[str],
) -> tuple[tuple[list[tuple[str, str]], _ConsolidatedTreeVerdict, str, list[_DroppedPatch]] | None, bool]:
    candidate = [(k, t) for k, t in remaining if k != key]
    if len(candidate) == len(remaining):
        return None, False
    verdict, snap, kept, c_drops = _verify_subset_tree(iso, candidate, extra_ids)
    if verdict is None:
        return None, False
    if _failing_ids_incomplete(verdict) or _has_unreadable_test_failure(verdict):
        return None, True
    extra_ids.update(_failed_test_ids(verdict))
    if not _verdict_improved(current, verdict):
        return None, False
    culprit = _DroppedPatch(
        key, iso.finding_ids_by_key.get(key, ()), "failed_verification", current.output_tail, check=current.step
    )
    return (kept, verdict, snap, [culprit, *c_drops]), False


def _isolate_combined_culprits(
    iso: _IsolationContext,
    accepted: Sequence[tuple[str, str]],
    initial_combined: _ConsolidatedTreeVerdict,
    extra_ids: set[str],
) -> tuple[list[tuple[str, str]], str, list[_DroppedPatch], _ConsolidatedTreeVerdict | None, bool]:
    remaining = list(accepted)
    current = initial_combined
    current_snap = ""
    drops: list[_DroppedPatch] = []
    if _failing_ids_incomplete(current) or _has_unreadable_test_failure(current):
        if iso.buildup_available:
            return remaining, "", [], None, True
        _drop_all_remaining(iso, remaining, current, drops)
        return [], "", drops, None, False
    extra_ids.update(_failed_test_ids(current))
    for key, _text in reversed(list(accepted)):
        if len(remaining) < 2:
            break
        trial, incomplete = _try_leave_one_out(iso, remaining, key, current, extra_ids)
        if incomplete and iso.buildup_available:
            return list(accepted), "", [], None, True
        if trial is None:
            continue
        remaining, current, current_snap, step_drops = trial
        drops.extend(step_drops)
        if current.lint_passed and current.tests_passed:
            return remaining, current_snap, drops, current, False
    if iso.buildup_available and len(accepted) > 1:
        # why: patches that break the same test hide each other here, so only adding them one by one tells them apart.
        return list(accepted), "", [], None, True
    _drop_all_remaining(iso, remaining, current, drops)
    return [], "", drops, None, False
