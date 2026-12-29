from __future__ import annotations

import dataclasses
import os
import tempfile

from sandbox_executor import workspace_mount
from sandbox_executor.agent_runner import SAVED_FIX_CHECK_ROLE
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.conflict_resolver_role import _CONTAINER_TRANSPORT, _transport_file
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.dispatch import _TARGETED_TEST_FLAGS, _dispatch_role
from sandbox_executor.flow.review import records
from sandbox_executor.flow.review.container_agent import container_agent
from sandbox_executor.flow.review.ledger_commit import _review_push_batching_suspended, _verified_rev
from sandbox_executor.flow.review.loop_iteration import _run_carried_pre_pass
from sandbox_executor.flow.review.loop_resolver_step import _proceed_on_pushed_head
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.refused_head_rollback import _roll_back_refused_resolver_head
from sandbox_executor.flow.review.resolver import (
    ResolverInput,
    ResolverOutcome,
    ReviewTarget,
    _build_resolver_container_payload,
    _push_resolver_head,
    _read_json_result_file,
)
from sandbox_executor.flow.review.resolver_partial_edits import (
    _discard_file,
    _forget_saved_fix,
    _git_or_raise,
    _PartialEditsError,
    _paths_in_head,
    _restore_paths_to_head,
    _saved_fix_record,
    _SavedPartialEdits,
    _write_scratch_index_patch,
)
from sandbox_executor.flow.review.targeted_local_tests import _recording_gate_runs, _resolver_test_summary
from sandbox_executor.flow.review.test_run_record import _SOURCE_RESOLVER_PRE_PUSH, _note_reported_test_runs
from sandbox_executor.resolver_result import ContainerResolverResult, read_container_resolver_result
from sandbox_executor.saved_fix_handover import remove_handover, remove_handover_of_another_branch, write_handover

_KNOWLEDGE_DIR = "holon-knowledge"
# why: git apply matches this pattern without path name rules, so the star also covers every deeper folder
_KNOWLEDGE_EXCLUDE = f"--exclude={_KNOWLEDGE_DIR}/*"
_LOG = "[Review Loop] Saved resolver fix"
_NO_COMMIT_REASON = "the saved fix check made no commit"
_KEPT_NOTE = "The patch file is kept"


class _SavedFixUnusable(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class _FixAttempt:
    head_changed: bool = False
    halted: bool = False


@dataclasses.dataclass(frozen=True)
class _AppliedFix:
    target: ReviewTarget
    patch_path: str
    edits: _SavedPartialEdits
    head_before: str
    iteration: int


def _patch_paths(repo: str, patch_path: str) -> list[str]:
    listed = _git_or_raise(["apply", "--numstat", "-z", _KNOWLEDGE_EXCLUDE, "--", patch_path], repo)
    return [record.split("\t", 2)[2] for record in listed.split("\0") if record.count("\t") >= 2]


def _use_up_saved_fix(context: FlowContext) -> None:
    _forget_saved_fix(context)
    # why: a resume killed before the stage ends reads the record from disk, and a used fix must not come back
    save_checkpoint(context, context.checkpoint_path, in_flight_stage=FlowStage.REVIEW)


def _usable_paths(repo: str, patch_path: str) -> list[str]:
    if not os.path.isfile(patch_path):
        raise _SavedFixUnusable("the patch file is missing")
    try:
        kept = _patch_paths(repo, patch_path)
    except _PartialEditsError as unreadable:
        raise _SavedFixUnusable(f"the patch cannot be read ({unreadable})") from unreadable
    if not kept:
        raise _SavedFixUnusable(f"the patch does not apply: it changes no path outside {_KNOWLEDGE_DIR}/")
    # why: the ledger under this folder is append-only, so a path of it that the exclusion let through refuses the patch
    if any(path == _KNOWLEDGE_DIR or path.startswith(f"{_KNOWLEDGE_DIR}/") for path in kept):
        raise _SavedFixUnusable(f"the patch does not apply: a path under {_KNOWLEDGE_DIR}/ was not excluded")
    status_args = ["--literal-pathspecs", "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames"]
    try:
        uncommitted = [record[3:] for record in _git_or_raise([*status_args, "--", *kept], repo).split("\0") if record]
        if uncommitted:
            raise _SavedFixUnusable(f"the worktree holds an uncommitted change to {', '.join(uncommitted)}")
        _git_or_raise(["apply", "--check", _KNOWLEDGE_EXCLUDE, "--", patch_path], repo)
    except _PartialEditsError as conflict:
        raise _SavedFixUnusable(f"the patch does not apply to the current head ({conflict})") from conflict
    return kept


def _restored(context: FlowContext, edits: _SavedPartialEdits) -> bool:
    try:
        _restore_paths_to_head(context.repo_dir, edits)
    except (_PartialEditsError, OSError) as failure:
        context.log(
            f"{_LOG}: could not restore {context.repo_dir} to its head ({failure}); "
            "the edits of the fix are still in the worktree."
        )
        return False
    return True


def _apply_fix(context: FlowContext, patch_path: str, kept: list[str]) -> _SavedPartialEdits:
    repo = context.repo_dir
    in_head = _paths_in_head(repo, kept)
    # why: outside the worktree, so the check never commits the filtered patch
    descriptor, filtered_patch = tempfile.mkstemp(prefix="holon-saved-fix-", suffix=".patch")
    os.close(descriptor)
    edits = _SavedPartialEdits(
        filtered_patch, [path for path in kept if path in in_head], [path for path in kept if path not in in_head]
    )
    try:
        _git_or_raise(["apply", _KNOWLEDGE_EXCLUDE, "--", patch_path], repo)
        _write_scratch_index_patch(repo, kept, filtered_patch)
    except (_PartialEditsError, OSError):
        _restored(context, edits)
        _discard_file(filtered_patch)
        raise
    return edits


def _run_container_check(context: FlowContext, fix: _AppliedFix) -> ContainerResolverResult:
    target = fix.target
    payload = _build_resolver_container_payload(context, target, fix.iteration, ResolverInput(findings=()))
    result_file = _transport_file(payload)
    check_args = [
        target.raw or target.head_branch or "HEAD",
        container_agent(context),
        context.model or "inherit",
        f"--iteration={fix.iteration}",
        f"--findings-file={_CONTAINER_TRANSPORT}",
        f"--result-file={_CONTAINER_TRANSPORT}",
    ]
    # why: the host dispatcher adds this flag only for the roles it knows, and this role is not one of them
    if context.targeted_review_tests is True:
        check_args.append(_TARGETED_TEST_FLAGS["review-loop"][0])
    try:
        exit_code = _dispatch_role(context, SAVED_FIX_CHECK_ROLE, check_args, result_file=result_file)
        result = _read_json_result_file(result_file)
    except (OSError, RuntimeError, ValueError) as failure:
        error = f"Saved fix check dispatch failed: {records._bounded_error_context(str(failure))}"
        return ContainerResolverResult([], fix.head_before, lint_passed=False, tests_passed=False, error=error)
    finally:
        _discard_file(result_file)
    return read_container_resolver_result(result, exit_code, fix.head_before)


def _leave_stopped_check(context: FlowContext, fix: _AppliedFix) -> None:
    local_head = _verified_rev(context.repo_dir, "HEAD")
    if local_head == fix.head_before:
        # why: the record is kept here, so the next resume must find these paths as the head has them
        _restored(context, fix.edits)
        return
    if not local_head:
        # why: without the head nobody knows whether these paths are committed, so a restore could delete them
        context.log(
            f"{_LOG} at {fix.patch_path}: the check was stopped and the head of the worktree cannot be read. "
            f"The edits of the fix are left as they are and the fix stays recorded. {_KEPT_NOTE}."
        )
        return
    # why: the head now holds the files which the fix adds, so a restore would delete committed files
    context.log(
        f"{_LOG} at {fix.patch_path} is committed as {local_head[:12]} but not pushed: the check was stopped. "
        f"The commit stays in the local branch. {_KEPT_NOTE}."
    )
    _use_up_saved_fix(context)


def _checked_outcome(rt: _LoopRuntime, fix: _AppliedFix) -> ResolverOutcome:
    context, iteration = rt.context, fix.iteration
    check_ended = False
    try:
        with _recording_gate_runs(rt, iteration):
            parsed = _run_container_check(context, fix)
            _note_reported_test_runs(context, _SOURCE_RESOLVER_PRE_PUSH, parsed.test_run, iteration)
        check_ended = True
    finally:
        if not check_ended:
            _leave_stopped_check(context, fix)
    _use_up_saved_fix(context)
    # why: a check without a commit reports the local head, which is ahead of the remote by unpushed ledger commits
    committed_head = "" if parsed.head_sha == fix.head_before else parsed.head_sha
    # why: the fix must be on the remote before any agent runs, so this push does not wait for the next ledger push
    with _review_push_batching_suspended(context):
        pushed, push_error = _push_resolver_head(context, fix.target, committed_head, parsed.error)
    return ResolverOutcome(
        head_sha=parsed.head_sha,
        pushed=pushed,
        lint_passed=parsed.lint_passed,
        tests_passed=parsed.tests_passed,
        error=parsed.error or push_error,
        failed_tests=parsed.failed_tests,
        test_summary=_resolver_test_summary(context, iteration, parsed.test_run, parsed.test_summary),
    )


def _halt_on_kept_commit(rt: _LoopRuntime, state: _ReviewLoopState, patch_path: str, error: str) -> _FixAttempt:
    state.resolver_error = records._bounded_error_context(error)
    state.carried_failed = True
    rt.context.log(
        f"{_LOG} at {patch_path} is committed but not pushed: {state.resolver_error}. "
        "The commit stays in the local branch; halting before any resolver or reviewer runs."
    )
    return _FixAttempt(halted=True)


def _hand_over(context: FlowContext, fix: _AppliedFix, outcome: ResolverOutcome) -> None:
    reason = outcome.error or _NO_COMMIT_REASON
    branch, filtered_patch = fix.target.head_branch, fix.edits.patch_path
    if write_handover(context.repo_dir, branch, filtered_patch, outcome.failed_tests, reason):
        waits = "the next resolver gets it as its starting point"
    else:
        waits = "it could not be handed over to the next resolver"
    context.log(
        f"{_LOG} at {fix.patch_path} did not pass the checks and is not pushed: "
        f"{records._bounded_error_context(reason)}. The worktree is as its head has it; {waits}. {_KEPT_NOTE}."
    )


def _settle(rt: _LoopRuntime, state: _ReviewLoopState, fix: _AppliedFix) -> _FixAttempt:
    context, target, patch_path = rt.context, fix.target, fix.patch_path
    outcome = _checked_outcome(rt, fix)
    committed = _verified_rev(context.repo_dir, "HEAD") != fix.head_before
    if outcome.error and committed:
        # why: only the commit of the fix is rolled back, so the ledger commits the remote does not have yet stay
        before_fix = dataclasses.replace(target, head_sha=fix.head_before)
        outcome = _roll_back_refused_resolver_head(context, before_fix, fix.iteration, outcome)
    local_head = _verified_rev(context.repo_dir, "HEAD")
    if local_head == fix.head_before:
        # why: a rolled back commit took its files with it, so only edits that never reached a commit are restored
        if committed or _restored(context, fix.edits):
            _hand_over(context, fix, outcome)
        return _FixAttempt()
    if outcome.error:
        return _halt_on_kept_commit(rt, state, patch_path, outcome.error)
    remove_handover(context.repo_dir)
    if not outcome.pushed:
        context.log(f"{_LOG} at {patch_path} passed the checks; commit {local_head[:12]} stays local. {_KEPT_NOTE}.")
        return _FixAttempt()
    context.log(f"{_LOG} at {patch_path} passed the checks and is pushed as {outcome.head_sha[:12]}. {_KEPT_NOTE}.")
    # why: the scope of a scoped re-review does not name the paths of this fix, so the new head needs a full review
    context.review_scope_paths = []
    state.resolved_target, state.ci_wait = dataclasses.replace(target, head_sha=outcome.head_sha), None
    _proceed_on_pushed_head(rt, state, outcome, outcome.head_sha)
    return _FixAttempt(head_changed=True)


def _try_saved_fix(rt: _LoopRuntime, state: _ReviewLoopState) -> _FixAttempt:
    context, target = rt.context, state.resolved_target
    patch_path = _saved_fix_record(context)
    cannot_check = workspace_mount.workspace_mounted() or rt.effective_dry_run or not rt.resolver_enabled
    if not patch_path or cannot_check or state.infra_error or target is None:
        return _FixAttempt()
    try:
        kept = _usable_paths(context.repo_dir, patch_path)
        head_before = _verified_rev(context.repo_dir, "HEAD")
        if not head_before:
            raise _SavedFixUnusable("the head of the worktree cannot be read")
        edits = _apply_fix(context, patch_path, kept)
    except (_SavedFixUnusable, _PartialEditsError, OSError) as refusal:
        _use_up_saved_fix(context)
        context.log(f"{_LOG} at {patch_path} is not used: {refusal}. {_KEPT_NOTE}; the worktree is as it was.")
        return _FixAttempt()
    context.log(f"{_LOG} at {patch_path} applied to {len(kept)} file(s); checking it before any agent runs.")
    fix = _AppliedFix(target, patch_path, edits, head_before, max(1, state.first_label - 1))
    try:
        return _settle(rt, state, fix)
    finally:
        _discard_file(edits.patch_path)


def _drop_handover_of_another_flow(rt: _LoopRuntime, state: _ReviewLoopState) -> None:
    target = state.resolved_target
    if rt.effective_dry_run or target is None:
        return
    # why: a flow that ended without a clean resolver pass leaves its handover in the worktree which this flow now uses
    if remove_handover_of_another_branch(rt.context.repo_dir, target.head_branch):
        rt.context.log(f"[Review Loop] Removed a saved fix handover that is not of branch '{target.head_branch}'.")


def _try_saved_fix_then_carried_pass(rt: _LoopRuntime, state: _ReviewLoopState) -> None:
    _drop_handover_of_another_flow(rt, state)
    attempt = _try_saved_fix(rt, state)
    # why: a commit that could not be pushed halts the review, so no resolver builds on a head the remote lacks
    if attempt.halted:
        return
    _run_carried_pre_pass(rt, state)
    state.carried_head_changed = state.carried_head_changed or attempt.head_changed
