from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.streaming_buildup import (
    _build_up_patches,
    _fixed_round_selection,
    _isolate_combined_culprits,
    _IsolationContext,
    _verify_subset_tree,
)
from sandbox_executor.flow.review.streaming_drops import _DroppedPatch, _format_drop_reason
from sandbox_executor.flow.review.streaming_landing import (
    _build_subset_snapshot,
    _CombinedTreeVerifier,
    _CombinedVerifier,
    _failed_test_ids,
    _failing_ids_incomplete,
    _has_unreadable_test_failure,
    _is_lint_verdict,
    _measure_lint_and_targeted,
    _restore_clean_snapshot,
    _verdict_lint_failed,
)
from sandbox_executor.flow.review.streaming_patches import _try_apply_patch
from sandbox_executor.git import run_git

if TYPE_CHECKING:
    from sandbox_executor.flow.context import FlowContext

_SingleVerifier = Callable[[str, str], _ConsolidatedTreeVerdict]
_COMPLETE_RUN_UNKNOWN_REASON = "the failures of the complete test run are not fully known"
_STOPPED_RUN_RE = re.compile(r"^!{3,} .*(?:Interrupted: |stopping after \d+ failure)", re.MULTILINE)


@dataclass(frozen=True)
class _SingleTryContext:
    worktree: str
    expected: str
    finding_ids_by_key: Mapping[str, tuple[str, ...]]
    single_verify: _SingleVerifier
    message_for: Callable[[tuple[str, ...]], str]
    combined_verify: _CombinedVerifier | None = None
    initial_verdict: _ConsolidatedTreeVerdict | None = None


@dataclass(frozen=True)
class _BaseBaseline:
    failed_ids: frozenset[str] = frozenset()
    lint_failed: bool = False
    snapshot: str = ""
    fixed_files: tuple[str, ...] = ()


def _single_patch_verifier(context: FlowContext, issues: Sequence[Any]) -> _SingleVerifier:
    by_key = {issue.issue_key: issue for issue in issues}
    target_branch = str(context.intent_data.get("target_branch") or "main")

    def verify_one(key: str, worktree: str) -> _ConsolidatedTreeVerdict:
        issue = by_key.get(key)
        named = sorted({row.path for row in (issue.findings if issue else ()) if row.path})
        changed = sorted(local_tests.changed_paths_since_merge_base(worktree, target_branch) or ())
        # why: single-patch fallback always runs lint and targeted affected tests, never the complete suite.
        return _measure_lint_and_targeted(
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


def _first_failure_message(ctx: _SingleTryContext, fallback: str | None) -> str:
    if ctx.initial_verdict is not None:
        return f"{ctx.initial_verdict.step} failed on the consolidated tree: {ctx.initial_verdict.output_tail}"
    return fallback or "all single-patch tries failed verification"


def _base_tree_baseline(
    ctx: _SingleTryContext, base_snapshot: str, round_failed_ids: set[str], fixed_files: tuple[str, ...]
) -> tuple[_BaseBaseline, _ConsolidatedTreeVerdict | None]:
    if ctx.combined_verify is None:
        return _BaseBaseline(snapshot=base_snapshot, fixed_files=fixed_files), None
    _restore_clean_snapshot(ctx.worktree, ctx.expected, base_snapshot)
    verdict = ctx.combined_verify(ctx.worktree, tuple(sorted(round_failed_ids)))
    _restore_clean_snapshot(ctx.worktree, ctx.expected, base_snapshot)
    base_ids = frozenset(_failed_test_ids(verdict))
    round_failed_ids.update(base_ids)
    return (
        _BaseBaseline(
            failed_ids=base_ids,
            lint_failed=_verdict_lint_failed(verdict),
            snapshot=base_snapshot,
            fixed_files=fixed_files,
        ),
        verdict,
    )


def _single_try_passes(
    verdict: _ConsolidatedTreeVerdict,
    baseline: _BaseBaseline,
    has_combined: bool,
    round_failed_ids: set[str],
) -> bool:
    if verdict.lint_passed and verdict.tests_passed:
        return True
    if not has_combined or (_verdict_lint_failed(verdict) and not baseline.lint_failed):
        return False
    if verdict.tests_passed or (_is_lint_verdict(verdict) and baseline.lint_failed):
        return True
    ids = set(_failed_test_ids(verdict))
    if ids and not _failing_ids_incomplete(verdict) and ids <= baseline.failed_ids:
        return True
    round_failed_ids.update(ids)
    return False


def _run_single_tries_loop(
    ctx: _SingleTryContext,
    applied_patches: Sequence[tuple[str, str]],
    base_snapshot: str,
    baseline: _BaseBaseline,
    round_failed_ids: set[str],
) -> tuple[list[tuple[str, str]], list[_ConsolidatedTreeVerdict], list[_DroppedPatch], str | None]:
    has_combined = ctx.combined_verify is not None
    accepted: list[tuple[str, str]] = []
    accepted_verdicts: list[_ConsolidatedTreeVerdict] = []
    drops: list[_DroppedPatch] = []
    snapshot = base_snapshot
    last_failure: str | None = None
    for key, text in applied_patches:
        fids = ctx.finding_ids_by_key.get(key, ())
        try_base = base_snapshot if has_combined else snapshot
        _restore_clean_snapshot(ctx.worktree, ctx.expected, try_base)
        new_snapshot, paths = _try_apply_patch(ctx.worktree, text, try_base)
        if new_snapshot is None:
            drop = _DroppedPatch(key, fids, "conflict", ", ".join(paths), paths=paths)
            drops.append(drop)
            last_failure = _format_drop_reason(drop)
            continue
        msg_keys = (key,) if has_combined else (*[k for k, _ in accepted], key)
        run_git(["commit", "-m", ctx.message_for(msg_keys)], cwd=ctx.worktree, env=_review_git_env(os.environ))
        verdict = ctx.single_verify(key, ctx.worktree)
        if _single_try_passes(verdict, baseline, has_combined, round_failed_ids):
            accepted.append((key, text))
            accepted_verdicts.append(verdict)
            if not has_combined:
                snapshot = new_snapshot
        else:
            drops.append(_DroppedPatch(key, fids, "failed_verification", verdict.output_tail, check=verdict.step))
            last_failure = f"{verdict.step} failed on single patch {key}: {verdict.output_tail}"
        _restore_clean_snapshot(ctx.worktree, ctx.expected, base_snapshot if has_combined else snapshot)
    return accepted, accepted_verdicts, drops, last_failure


def _finalize_accepted_commit(
    ctx: _SingleTryContext,
    accepted: Sequence[tuple[str, str]],
    snapshot: str,
    drops: Sequence[_DroppedPatch],
    verdict: _ConsolidatedTreeVerdict,
) -> tuple[str, tuple[str, ...], tuple[_DroppedPatch, ...], str | None, _ConsolidatedTreeVerdict]:
    keys = tuple(key for key, _ in accepted)
    _restore_clean_snapshot(ctx.worktree, ctx.expected, snapshot)
    run_git(["commit", "-m", ctx.message_for(keys)], cwd=ctx.worktree, env=_review_git_env(os.environ))
    new_sha = run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=ctx.worktree).stdout.strip()
    return new_sha, keys, tuple(drops), None, verdict


def _verify_and_isolate_combined(
    ctx: _SingleTryContext,
    accepted: Sequence[tuple[str, str]],
    drops: list[_DroppedPatch],
    baseline: _BaseBaseline,
    round_failed_ids: set[str],
) -> tuple[str, tuple[str, ...], tuple[_DroppedPatch, ...], str | None, _ConsolidatedTreeVerdict | None]:
    assert ctx.combined_verify is not None
    iso = _IsolationContext(
        ctx.worktree,
        ctx.expected,
        ctx.finding_ids_by_key,
        ctx.combined_verify,
        ctx.message_for,
        baseline.failed_ids,
        base_lint_failed=baseline.lint_failed,
        buildup_available=_buildup_available(ctx, baseline.fixed_files),
    )
    final_verdict, final_snap, kept, conflict_drops = _verify_subset_tree(iso, accepted, round_failed_ids)
    drops.extend(conflict_drops)
    if final_verdict is None:
        return ctx.expected, (), tuple(drops), _first_failure_message(ctx, None), None
    if final_verdict.lint_passed and final_verdict.tests_passed:
        return _finalize_accepted_commit(ctx, kept, final_snap, drops, final_verdict)
    surviving, surv_snap, iso_drops, surv_verdict, saw_incomplete = _isolate_combined_culprits(
        iso, kept, final_verdict, round_failed_ids
    )
    if saw_incomplete and iso.buildup_available:
        sha, keys, buildup_drops, err, verdict = _build_up_patches(
            ctx, kept, baseline.snapshot, baseline.fixed_files, round_failed_ids
        )
        return sha, keys, (*drops, *buildup_drops), err, verdict
    drops.extend(iso_drops)
    if not surviving or surv_verdict is None:
        return ctx.expected, (), tuple(drops), _first_failure_message(ctx, None), None
    return _finalize_accepted_commit(ctx, surviving, surv_snap, drops, surv_verdict)


def _is_full_suite_verdict(verdict: _ConsolidatedTreeVerdict | None) -> bool:
    if verdict is None:
        return False
    return verdict.test_mode == "full" or "task test" in (verdict.step or "")


def _complete_run_failures_unknown(verdict: _ConsolidatedTreeVerdict) -> bool:
    if not _is_full_suite_verdict(verdict) or verdict.tests_passed:
        return False
    file_failed_to_collect = any("::" not in test_id for test_id in _failed_test_ids(verdict))
    run_stopped_early = _STOPPED_RUN_RE.search(verdict.output_tail or "") is not None
    return file_failed_to_collect or run_stopped_early or _failing_ids_incomplete(verdict)


def _buildup_available(ctx: _SingleTryContext, fixed_files: tuple[str, ...]) -> bool:
    if not fixed_files:
        return False
    if ctx.initial_verdict is None or not _is_full_suite_verdict(ctx.initial_verdict):
        return True
    # why: the build-up runs only the fixed selection, so it cannot prove a failure in any other file gone.
    return {test_id.split("::", 1)[0] for test_id in _failed_test_ids(ctx.initial_verdict)} <= set(fixed_files)


def _finalize_without_combined(
    ctx: _SingleTryContext,
    accepted: Sequence[tuple[str, str]],
    accepted_verdicts: Sequence[_ConsolidatedTreeVerdict],
    drops: list[_DroppedPatch],
    last_failure: str | None,
) -> tuple[str, tuple[str, ...], tuple[_DroppedPatch, ...], str | None, _ConsolidatedTreeVerdict | None]:
    snapshot, kept, conflict_drops = _build_subset_snapshot(
        ctx.worktree, ctx.expected, accepted, ctx.finding_ids_by_key
    )
    drops.extend(conflict_drops)
    if not kept:
        return ctx.expected, (), tuple(drops), _first_failure_message(ctx, last_failure), None
    return _finalize_accepted_commit(ctx, kept, snapshot, drops, _merged_single_verdict(accepted_verdicts))


def _round_fixed_files(ctx: _SingleTryContext, applied_patches: Sequence[tuple[str, str]]) -> tuple[str, ...]:
    if not isinstance(ctx.combined_verify, _CombinedTreeVerifier):
        return ()
    return _fixed_round_selection(
        ctx.worktree,
        applied_patches,
        ctx.combined_verify.finding_paths_by_key,
        ctx.combined_verify.target_branch,
    )


def _drop_all_after_first_run(
    ctx: _SingleTryContext,
    applied_patches: Sequence[tuple[str, str]],
    first_run: _ConsolidatedTreeVerdict,
    reason: str = "",
) -> tuple[str, tuple[str, ...], tuple[_DroppedPatch, ...], str | None, _ConsolidatedTreeVerdict | None]:
    lead = f"{reason}: " if reason else ""
    drops = tuple(
        _DroppedPatch(
            key,
            ctx.finding_ids_by_key.get(key, ()),
            "failed_verification",
            f"{lead}{first_run.output_tail}",
            check=first_run.step,
        )
        for key, _ in applied_patches
    )
    return ctx.expected, (), drops, f"{lead}{_first_failure_message(ctx, None)}", None


def _handle_initial_verdict(
    ctx: _SingleTryContext,
    applied_patches: Sequence[tuple[str, str]],
    base_snapshot: str,
    fixed_files: tuple[str, ...],
) -> tuple[str, tuple[str, ...], tuple[_DroppedPatch, ...], str | None, _ConsolidatedTreeVerdict | None] | None:
    initial = ctx.initial_verdict
    if initial is None:
        return None
    if _complete_run_failures_unknown(initial):
        return _drop_all_after_first_run(ctx, applied_patches, initial, _COMPLETE_RUN_UNKNOWN_REASON)
    if fixed_files and _failing_ids_incomplete(initial):
        return _build_up_patches(ctx, applied_patches, base_snapshot, fixed_files, _failed_test_ids(initial))
    if ctx.combined_verify is not None and _has_unreadable_test_failure(initial):
        return _drop_all_after_first_run(ctx, applied_patches, initial)
    return None


def _try_patches_singly(
    ctx: _SingleTryContext,
    applied_patches: Sequence[tuple[str, str]],
) -> tuple[str, tuple[str, ...], tuple[_DroppedPatch, ...], str | None, _ConsolidatedTreeVerdict | None]:
    consolidated_files = _round_fixed_files(ctx, applied_patches)
    run_git(["reset", "--hard", ctx.expected], cwd=ctx.worktree)
    run_git(["clean", "-fd"], cwd=ctx.worktree, check=False)
    base_snapshot = run_git(["rev-parse", "HEAD^{tree}"], cwd=ctx.worktree).stdout.strip()
    # why: each tree lists only the test files it has, so a renamed or deleted test file is found in the base tree only.
    fixed_files = tuple(sorted({*consolidated_files, *_round_fixed_files(ctx, applied_patches)}))
    early = _handle_initial_verdict(ctx, applied_patches, base_snapshot, fixed_files)
    if early is not None:
        return early
    round_failed_ids = set(_failed_test_ids(ctx.initial_verdict)) if ctx.initial_verdict is not None else set()
    baseline, base_verdict = _base_tree_baseline(ctx, base_snapshot, round_failed_ids, fixed_files)
    if (
        base_verdict is not None
        and _failing_ids_incomplete(base_verdict)
        and _buildup_available(ctx, baseline.fixed_files)
    ):
        return _build_up_patches(ctx, applied_patches, base_snapshot, fixed_files, round_failed_ids)
    accepted, accepted_verdicts, drops, last_failure = _run_single_tries_loop(
        ctx, applied_patches, base_snapshot, baseline, round_failed_ids
    )
    if not accepted:
        return ctx.expected, (), tuple(drops), _first_failure_message(ctx, last_failure), None
    if ctx.combined_verify is None:
        return _finalize_without_combined(ctx, accepted, accepted_verdicts, drops, last_failure)
    return _verify_and_isolate_combined(ctx, accepted, drops, baseline, round_failed_ids)
