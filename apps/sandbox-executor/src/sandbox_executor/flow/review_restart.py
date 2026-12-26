from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.github.adapter import PR_HEAD_TIMEOUT_SECONDS, GitHubAdapter
from sandbox_executor.flow.github.approval_invalidation import gh_comment_poster
from sandbox_executor.flow.github.ci_final_head import _bookkeeping_only, _git_changed_paths
from sandbox_executor.flow.github.ci_head_checks import FAILED, PASSED
from sandbox_executor.flow.github.ci_reverify import _consensus_of, _same_commit, approved_head_of
from sandbox_executor.flow.review.approval_carry_over import merged_head_coverage
from sandbox_executor.flow.review.approval_coverage import CHANGED, SAME_FINGERPRINT
from sandbox_executor.flow.review.approval_fingerprint import _adds_amendment_row, _own_amendment_branches
from sandbox_executor.flow.review.approval_gates import diff_gate_of, record_diff_gate
from sandbox_executor.flow.review.approval_revision import _AMENDED, _UNKNOWN_REVISION
from sandbox_executor.flow.review.consensus_withdrawal import (
    WithdrawalSeams,
    _reset_review,
    withdraw_consensus,
    withdrawn_consensus_of,
)
from sandbox_executor.flow.review.delta_review import delta_state_of
from sandbox_executor.flow.review.merged_head_gate import (
    MergedHeadSeams,
    format_merged_head_ci,
    gate_merged_head_ci,
    gate_record,
    stage4_ci_record,
)
from sandbox_executor.flow.review.merged_head_resume import (
    pending_scoped_restart,
    resumed_restart,
    withdraw_after_rejected_restart,
)
from sandbox_executor.flow.review.merged_head_routing import refuse_calibration, route_merged_head_failure
from sandbox_executor.git import run_git

MAX_MERGED_HEAD_REVIEW_RESTARTS = 3
NO_APPROVAL = "no Stage 4 approval recorded"
_DEFERRED_HEAD_KEY = "deferred_merged_head"
_PUSHED_KEY = "calibration_pushed"
_GATE_RECORD_KEYS = frozenset({"state", "head_sha", "runs", "reruns", "reason"})
_NOTHING_PUSHED = "nothing was calibrated or pushed"
_ALREADY_PUSHED = "the calibration commits are already pushed"
_NOT_PUSHED = "no calibration commit was pushed to the execution branch"
_NO_COMMIT_ON_HEAD = "No calibration commit was pushed for this head."
_COMMITS_ON_HEAD = "This head carries the pushed calibration commits."
_NONE_RECORDED = "none recorded"
_AMENDED_AFTER_APPROVAL = "the intent was amended after the approval"
_REVISION_WITHDRAWALS = {
    _AMENDED: "an intent amendment row was recorded after the approval",
    _UNKNOWN_REVISION: "the intent ledger could not show that the approval saw the newest intent amendment row",
}


def _execution_head(context: FlowContext, seams: MergedHeadSeams) -> str | None:
    if seams.head_reader is not None:
        return seams.head_reader()
    branch, repo_dir = str(context.execution_branch), context.target_worktree
    proc = run_git(["rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}"], cwd=repo_dir, check=False)
    sha = str(proc.stdout or "").strip() if proc.returncode == 0 else ""
    return sha or GitHubAdapter(repo_dir, dict(seams.proxy_env or {})).pr_head_sha(branch, PR_HEAD_TIMEOUT_SECONDS)


def _git_bookkeeping_move(repo_dir: str, branches: frozenset[str] = frozenset()) -> Callable[[str, str], bool]:

    def moved(approved: str, head: str) -> bool:
        merges = run_git(["rev-list", "--merges", f"{approved}..{head}"], cwd=repo_dir, check=False)
        if (
            merges.returncode != 0
            or str(merges.stdout or "").strip()
            or _adds_amendment_row(repo_dir, approved, head, branches)
        ):
            return False
        return _bookkeeping_only(_git_changed_paths(repo_dir, {})(approved, head))

    return moved


def _skip_reason(context: FlowContext) -> str | None:
    if context.dry_run or context.skip_push or not context.execution_branch:
        return "dry run" if context.dry_run else "push skipped" if context.skip_push else "no execution branch"
    return None


def _refuse_unapproved(context: FlowContext, start: str) -> tuple[StageResult, dict[str, Any]]:
    record = gate_record("refused", "", [], [], NO_APPROVAL)
    error = (
        f"Calibrate stage refused: {NO_APPROVAL} for execution branch {context.execution_branch}; "
        "nothing was calibrated or pushed. Run the review stage first (resume from review) to record an approval."
    )
    return _stage_failure(context, FlowStage.CALIBRATE, start, error, merged_head_ci=record), record


def _recorded_push(context: FlowContext, record: dict[str, Any]) -> bool | None:
    earlier = context.stage_results.get(FlowStage.CALIBRATE.value)
    payload = earlier.payload if earlier is not None else {}
    pushed, head = payload.get(_PUSHED_KEY), (payload.get("merged_head_ci") or {}).get("head_sha")
    return pushed if isinstance(pushed, bool) and head and head == record.get("head_sha") else None


def _settled_before_head_check(context: FlowContext, start: str) -> tuple[StageResult | None, dict[str, Any]] | None:
    resumed = resumed_restart(context, start)
    # why: a resume after a withdrawal or a scoped restart runs Stage 4 again first.
    if resumed is not None:
        stopped, pushed = resumed[0], _recorded_push(context, resumed[1])
        # why: the resumed stop is rebuilt from the consensus, which does not say whether the calibration was pushed.
        if stopped is not None and pushed is not None:
            stopped.payload[_PUSHED_KEY] = pushed
        return resumed
    skip = _skip_reason(context)
    if skip:
        context.log(f"Merged-head CI gate skipped: {skip}.")
        return None, gate_record("skipped", "", reason=skip)
    # why: dry run and skip_push publish nothing, so only a publishing run needs a recorded approval.
    return None if approved_head_of(context) else _refuse_unapproved(context, start)


def _decide(
    context: FlowContext, start: str, record: dict[str, Any], seams: MergedHeadSeams
) -> tuple[StageResult | None, dict[str, Any]]:
    if record["state"] == PASSED:
        return None, record
    if record["state"] == FAILED:
        return route_merged_head_failure(context, start, record, seams, withdraw_consensus)
    return refuse_calibration(context, start, record), record


def _defer_head_ci(context: FlowContext, approved: str, head: str, annotation: dict[str, Any]) -> dict[str, Any]:
    context.log(
        f"Merged-head CI gate: head {head} is not the approved head {approved}; its CI is waited for once on the "
        "final head after the calibration push."
    )
    reason = "the CI wait is deferred to the final head after the calibration push"
    record = {**gate_record("deferred", head, [], [], reason), **annotation}
    context.review_state[_DEFERRED_HEAD_KEY] = record
    return record


def _recorded_or_none(value: Any) -> str:
    return _NONE_RECORDED if value is None or value == "" else str(value)


def _log_covering_approval(context: FlowContext, head: str, approved: str) -> None:
    consensus = _consensus_of(context)
    iteration, fingerprint = (_recorded_or_none(consensus.get(key)) for key in ("iterations", "approval_fingerprint"))
    context.log(
        f"Stage 5 approval covering final head {head}: iteration {iteration}, approved head {approved}, "
        f"fingerprint {fingerprint}"
    )


def _gate_head(
    context: FlowContext, seams: MergedHeadSeams, defer_ci_wait: bool
) -> tuple[StageResult | None, dict[str, Any]]:
    start = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    settled = _settled_before_head_check(context, start)
    if settled is not None:
        return settled
    approved, head = str(approved_head_of(context)), _execution_head(context, seams)
    if not head:
        record = gate_record("unknown", "", [], [], "the execution head could not be read")
        return _decide(context, start, record, seams)
    moved = seams.bookkeeping_move or _git_bookkeeping_move(context.target_worktree, _own_amendment_branches(context))
    if _same_commit(approved, head) or moved(approved, head):
        record = stage4_ci_record(context, head)
        context.log(
            f"Stage 5 relies on Stage 4 CI for head {head} (approved {approved}). {format_merged_head_ci(record)}"
        )
        _log_covering_approval(context, head, approved)
        return None, record
    coverage, annotation = merged_head_coverage(context, approved, head)
    if coverage == SAME_FINGERPRINT:
        _log_covering_approval(context, head, approved)
    if (reason := _REVISION_WITHDRAWALS.get(coverage)) is not None:
        annotation = {**gate_record(FAILED, head, [], [], reason), "withdrawal_reason": reason}
    # why: a PR-own change that differs from the approved one, or an intent the approval may not have seen, sends
    # why: Stage 4 to review it again.
    if coverage == CHANGED or reason is not None:
        return _decide(context, start, annotation, seams)
    if defer_ci_wait:
        return None, _defer_head_ci(context, approved, head, annotation)
    context.log(f"Merged-head CI gate: head {head} is not the approved head {approved}; waiting for its CI.")
    record = {**gate_merged_head_ci(context, context.target_worktree, head, seams), **annotation}
    context.log(format_merged_head_ci(record))
    return _decide(context, start, record, seams)


def stage5_merged_head_gate(
    context: FlowContext,
    seams: MergedHeadSeams | None = None,
    *,
    defer_ci_wait: bool = False,
    starts_stage_run: bool = False,
) -> tuple[StageResult | None, dict[str, Any]]:
    # why: a run that failed before its settle leaves its record, which must not be settled against a later approval.
    if starts_stage_run:
        context.review_state.pop(_DEFERRED_HEAD_KEY, None)
    stopped, record = _gate_head(context, seams or MergedHeadSeams(), defer_ci_wait)
    # why: a deferral belongs to one stage run, so a gate called without deferral and every gate stop drop it.
    if stopped is not None or not defer_ci_wait:
        context.review_state.pop(_DEFERRED_HEAD_KEY, None)
    return stopped, record


def _pushed_claim(pushed: bool) -> str:
    return _ALREADY_PUSHED if pushed else _NOT_PUSHED


def _correct_pushed_claim(context: FlowContext, stopped: StageResult, pushed: bool) -> None:
    # why: the restart cap words its error from this mark, because the calibration ran before this stop.
    stopped.payload[_PUSHED_KEY] = pushed
    if stopped.status != StageStatus.FAILED or _NOTHING_PUSHED not in str(stopped.error):
        return
    stopped.error = str(stopped.error).replace(_NOTHING_PUSHED, _pushed_claim(pushed))
    context.log(stopped.error)
    context.stage_results[FlowStage.CALIBRATE.value] = stopped


def _pushed_withdrawal(context: FlowContext, seams: WithdrawalSeams | None) -> WithdrawalSeams:
    seams = seams or WithdrawalSeams()

    # why: the withdrawal comment says no calibration commit reached the head, which is false after the push.
    def poster(pr_target: str, body: str) -> bool:
        post = seams.poster or gh_comment_poster(context.target_worktree)
        return post(pr_target, body.replace(_NO_COMMIT_ON_HEAD, _COMMITS_ON_HEAD))

    return replace(seams, poster=poster)


def _settle_deferred_head(
    context: FlowContext, seams: MergedHeadSeams | None = None, *, pushed: bool
) -> tuple[StageResult | None, dict[str, Any] | None]:
    stored = context.review_state.pop(_DEFERRED_HEAD_KEY, None)
    if stored is None:
        return None, None
    # why: a damaged checkpoint still names a deferred wait, so it waits without the carry-over annotation.
    deferred = stored if isinstance(stored, dict) else {}
    seams, start = seams or MergedHeadSeams(), datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if pushed:
        seams = replace(seams, withdrawal=_pushed_withdrawal(context, seams.withdrawal))
    merged_head = str(deferred.get("head_sha") or "")
    head = _execution_head(context, seams) or merged_head
    context.log(f"Stage 5 waits once for CI on final head {head} (deferred merged head {merged_head}).")
    annotation = {key: value for key, value in deferred.items() if key not in _GATE_RECORD_KEYS}
    record = {**gate_merged_head_ci(context, context.target_worktree, head, seams), **annotation}
    context.log(format_merged_head_ci(record))
    stopped, settled = _decide(context, start, record, seams)
    if stopped is not None:
        _correct_pushed_claim(context, stopped, pushed)
    return stopped, settled


# why: an approval that no longer counts and stays approved in a loaded context would take a halted flow out of draft,
# why: and its reviewed head would let the next pass review only the lines changed since it
def _withdraw_uncounted_approval(context: FlowContext, reason: str) -> None:
    approved, gate = approved_head_of(context), diff_gate_of(context)
    if approved:
        withdrawn = {"merged_head": "", "approved_head": approved, "action_id": None, "review_restarted": True}
        _reset_review(context, {**withdrawn, "reason": reason}, halted=True)
    if gate is not None and gate.approved:
        record_diff_gate(context, replace(gate, approved=False))
    delta_state_of(context)["last_reviewed_head"] = ""


def approval_stands(context: FlowContext, result: StageResult) -> bool:
    latest = context.stage_results.get(FlowStage.REVIEW.value) or result
    approved = result.status == StageStatus.APPROVED and latest.status == StageStatus.APPROVED
    return approved and withdrawn_consensus_of(context) is None and pending_scoped_restart(context) is None


def _run_calibrate(
    context: FlowContext,
    run_stage: Callable[[FlowStage], StageResult],
    record: Callable[[FlowStage, StageResult], None],
    restarts: int,
) -> StageResult:
    context.merged_head_restart_allowed = restarts < MAX_MERGED_HEAD_REVIEW_RESTARTS
    result = run_stage(FlowStage.CALIBRATE)
    if (
        result.stage == FlowStage.CALIBRATE
        and result.payload.get("review_restart")
        and restarts >= MAX_MERGED_HEAD_REVIEW_RESTARTS
    ):
        head, pushed = (result.payload.get("merged_head_ci") or {}).get("head_sha"), result.payload.get(_PUSHED_KEY)
        outcome = "nothing calibrated" if pushed is None else _pushed_claim(pushed)
        error = f"merged head CI failed after {restarts} review restarts (last head {head}); {outcome}."
        context.log(error)
        payload = {**result.payload, "review_restart": False, "review_restarts": restarts}
        result = StageResult(
            FlowStage.CALIBRATE, StageStatus.FAILED, result.start_time, result.end_time, payload, error
        )
    record(FlowStage.CALIBRATE, result)
    return result


def _restart_note(result: StageResult) -> str:
    gate = result.payload.get("merged_head_ci") or {}
    if result.payload.get("scoped_restart"):
        cls = (result.payload.get("ci_routing") or {}).get("classification")
        return (
            f"CI defect ({cls}) on merged head {gate.get('head_sha')}: restarting Stage 4 with the resolver on the CI "
            "finding; the diff approval stands"
        )
    recorded = (result.payload.get("consensus_withdrawal") or {}).get("reason")
    why = gate.get("withdrawal_reason") or recorded or f"CI failed on merged head {gate.get('head_sha')}"
    return f"Consensus withdrawn: {why}; restarting Stage 4 at iteration 1"


def _sync_refusal_before_review(context: FlowContext, review: StageResult) -> bool:
    boundary = review.payload.get("sync_boundary")
    if boundary:
        context.log(f"Stage 4 failed at its {boundary} target sync before any review ran; nothing withdrawn.")
    return bool(boundary)


def calibrate_with_review_restart(
    context: FlowContext,
    run_stage: Callable[[FlowStage], StageResult],
    record: Callable[[FlowStage, StageResult], None],
) -> StageResult:
    restarts = 0
    result = _run_calibrate(context, run_stage, record, restarts)
    while result.stage == FlowStage.CALIBRATE and result.payload.get("review_restart"):
        restarts += 1
        gate, scoped = result.payload.get("merged_head_ci") or {}, bool(result.payload.get("scoped_restart"))
        # why: read before the restarted Stage 4 replaces the consensus.
        approved = result.payload.get("approved_head")
        context.log(f"{_restart_note(result)} (restart {restarts} of {MAX_MERGED_HEAD_REVIEW_RESTARTS}).")
        review = run_stage(FlowStage.REVIEW)
        record(FlowStage.REVIEW, review)
        if review.status != StageStatus.APPROVED:
            if _sync_refusal_before_review(context, review):
                return review
            if scoped and gate.get("head_sha"):
                seams = _pushed_withdrawal(context, None) if result.payload.get(_PUSHED_KEY) else None
                withdraw_after_rejected_restart(context, gate, approved, seams)
            return review
        result = _run_calibrate(context, run_stage, record, restarts)
    return result
