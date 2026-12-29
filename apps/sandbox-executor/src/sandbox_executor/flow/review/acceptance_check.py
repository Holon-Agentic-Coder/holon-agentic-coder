from __future__ import annotations

import contextlib
import functools
import json
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    COVERS_HEAD_KEY,
    AcceptanceReplyFailure,
    CriterionVerdict,
    acceptance_record,
    acceptance_record_reusable,
    acceptance_request,
    criteria_verdicts,
    normalised_criterion,
)
from sandbox_executor.flow.conflict_resolver_role import _transport_file
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.criterion_evidence import (
    AskedIssueState,
    HeadEvalContext,
    bare_test_nodes,
    changed_paths_at_head,
    cited_test_exists,
    deleted_or_renamed_at_head,
    exists_at_head,
    file_exists_at_head,
    read_asked_issue_state,
    read_pull_request_base,
    resolves_to_source_code_name,
    test_exists_at_head,
    tracked_paths_at_head,
)
from sandbox_executor.flow.dispatch import _dispatch_role
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.review import asked_criteria_note, loop_state
from sandbox_executor.flow.review.acceptance_gate_rules import PullRequestEvidence, evaluate_boxes
from sandbox_executor.flow.review.acceptance_verdict import judged_result
from sandbox_executor.flow.review.approval_fingerprint import (
    approval_fingerprint_of,
    fingerprints_match,
    is_bookkeeping_only_move,
)
from sandbox_executor.flow.review.carried_settlement import ci_status_is_green
from sandbox_executor.flow.review.ci_unchanged_guard import _evaluate_iteration_exit
from sandbox_executor.flow.review.container_agent import container_agent
from sandbox_executor.flow.review.ensemble import _review_base_ref
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.open_for_person import _code_can_meet, _unmet_words
from sandbox_executor.flow.review.split_acceptance import asked_on
from sandbox_executor.flow.review.verdict import ConsensusVerdict
from sandbox_executor.git_repository import GitCommandError
from sandbox_executor.quota_park import read_quota_stop
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_ensemble_types import ReviewCounts, ReviewerResult, ReviewerStatus
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_request import build_scoped_diff
from sandbox_executor.review_target import ReviewTarget, _fetched_branch_ref

NOT_APPLICABLE = "not_applicable"
MET = "met"
UNMET = "unmet"
FAILED = "failed"
ACCEPTANCE_STATUSES = (NOT_APPLICABLE, MET, UNMET, FAILED)
ACCEPTANCE_FAILURE_KEY = "acceptance_failure"
ACCEPTANCE_FINDING_PREFIX = "ACC"
_CONTAINER_TRANSPORT = "/tmp/review_result.json"


@dataclass(frozen=True)
class AcceptanceOutcome:
    status: str
    record: dict[str, Any] | None = None
    unmet: tuple[tuple[str, str], ...] = ()
    failure: str | None = None

    def __post_init__(self) -> None:
        if self.status not in ACCEPTANCE_STATUSES:
            raise ValueError(f"unknown acceptance status {self.status!r}")


def asked_issue_state(
    context: FlowContext, github: GitForge, pr_number: str = ""
) -> AskedIssueState | AcceptanceOutcome:
    loaded = read_asked_issue_state(context, github, pr_number)
    if loaded is None:
        return AcceptanceOutcome(NOT_APPLICABLE)
    if isinstance(loaded, str):
        return AcceptanceOutcome(FAILED, failure=loaded)
    return loaded


def with_pull_request_base(
    target: ReviewTarget, github: GitForge, pr_number: str, repo_dir: str, target_branch: str
) -> ReviewTarget | AcceptanceOutcome:
    if target.base_branch or not pr_number:
        return target
    base = read_pull_request_base(github, pr_number)
    if base is None:
        return AcceptanceOutcome(FAILED, failure=f"the base branch of pull request #{pr_number} could not be read")
    try:
        ref, problem = (base, "") if base in ("", target_branch) else _fetched_branch_ref(repo_dir, base, "base branch")
    except OSError as exc:
        ref, problem = None, redact_agent_secrets(str(exc))
    if ref is None:
        return AcceptanceOutcome(FAILED, failure=problem)
    return replace(target, base_branch=base or None)


def _pr_number_of(state: loop_state._ReviewLoopState) -> str:
    target = state.resolved_target
    number = target.pr_number if target is not None and target.pr_number else state.pr_res.get("pr_number")
    return str(number or "")


def review_consensus(context: FlowContext) -> dict[str, Any]:
    review = context.stage_results.get(FlowStage.REVIEW.value)
    payload = review.payload if review is not None and isinstance(review.payload, dict) else {}
    consensus = payload.get("consensus")
    return consensus if isinstance(consensus, dict) else {}


def _head_covers(repo_dir: str, base_branch: str, recorded_head: str, head_sha: str) -> bool:
    if is_bookkeeping_only_move(repo_dir, recorded_head, head_sha):
        return True
    # why: a mechanical target merge keeps the change fingerprint, which approval coverage also accepts
    recorded = approval_fingerprint_of(repo_dir, recorded_head, base_branch)
    return fingerprints_match(recorded, approval_fingerprint_of(repo_dir, head_sha, base_branch))


def record_head_covers(context: FlowContext, repo_dir: str, base_branch: str = "") -> Callable[[str, str], bool]:
    base = base_branch or str(review_consensus(context).get("base_branch") or context.target_branch)
    return functools.partial(_head_covers, repo_dir, base)


def covering_record(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState, criteria: Sequence[str], head_sha: str
) -> dict[str, Any] | None:
    covers = record_head_covers(rt.context, rt.repo_dir, state.effective_base_branch)
    for record in (state.acceptance_record, review_consensus(rt.context).get(ACCEPTANCE_RECORD_KEY)):
        if isinstance(record, dict) and acceptance_record_reusable(record, criteria, head_sha, covers):
            return dict(record)
    return None


def _container_args(context: FlowContext, target: ReviewTarget) -> list[str]:
    return [
        target.raw or target.head_branch or "HEAD",
        container_agent(context),
        context.model or "inherit",
        "--acceptance-check",
        f"--acceptance-request-file={_CONTAINER_TRANSPORT}",
        f"--result-file={_CONTAINER_TRANSPORT}",
    ]


def _read_result(transport: str) -> dict[str, Any]:
    with contextlib.suppress(OSError, ValueError), open(transport, encoding="utf-8") as handle:
        loaded = json.load(handle)
        if isinstance(loaded, dict):
            return loaded
    return {}


def dispatch_acceptance_check(
    context: FlowContext, target: ReviewTarget, criteria: Sequence[str], target_branch: str
) -> dict[str, Any]:
    base_ref = _review_base_ref(context.target_worktree, target, target_branch)
    diff, _scoped = build_scoped_diff(context.target_worktree, base_ref, target.head_sha)
    transport = _transport_file(acceptance_request(criteria, diff, target.head_sha))
    try:
        exit_code = _dispatch_role(context, "review-loop", _container_args(context, target), result_file=transport)
        result = _read_result(transport)
    finally:
        with contextlib.suppress(OSError):
            os.remove(transport)
    if exit_code != 0:
        cause = result.get("cause") or f"the container exited with code {exit_code}"
        return {"status": FAILED, "cause": cause, **({"quota_stop": True} if result.get("quota_stop") else {})}
    return result


def _judge_head(
    rt: _LoopRuntime, target: ReviewTarget, criteria: Sequence[str], head_sha: str
) -> tuple[CriterionVerdict, ...] | AcceptanceReplyFailure:
    if not criteria:
        return ()
    run_check = rt.run_acceptance_check_fn or dispatch_acceptance_check
    try:
        result = run_check(rt.context, target, list(criteria), target.base_branch or rt.target_branch)
    except (OSError, GitCommandError, RuntimeError) as exc:
        return AcceptanceReplyFailure(f"{type(exc).__name__}: {redact_agent_secrets(str(exc))}")
    return judged_result(result, criteria, head_sha)


def evaluate_record_at_head(
    record: dict[str, Any], issue_state: AskedIssueState, head_eval: HeadEvalContext
) -> AcceptanceOutcome:
    verdicts = criteria_verdicts(record.get("verdicts"), issue_state.criteria)
    if isinstance(verdicts, AcceptanceReplyFailure):
        return AcceptanceOutcome(FAILED, failure=verdicts.cause)
    diff_range = (head_eval.repo_dir, head_eval.base_branch, head_eval.head_sha)
    changed, deleted_or_renamed = changed_paths_at_head(*diff_range), deleted_or_renamed_at_head(*diff_range)
    if changed is None or deleted_or_renamed is None:
        unreadable = f"the changed paths of {head_eval.head_sha} against {head_eval.base_branch} could not be read"
        return AcceptanceOutcome(FAILED, failure=unreadable)
    evidence = PullRequestEvidence(
        changed_paths=changed,
        ci_green=head_eval.ci_green,
        intent_criteria=issue_state.intent_criteria,
        recorded={normalised_criterion(v.criterion): v for v in verdicts},
        path_exists_at_head=functools.partial(exists_at_head, head_eval.repo_dir, head_eval.head_sha),
        file_exists_at_head=functools.partial(file_exists_at_head, head_eval.repo_dir, head_eval.head_sha),
        tracked_paths_at_head=functools.partial(tracked_paths_at_head, head_eval.repo_dir, head_eval.head_sha),
        test_exists_at_head=functools.partial(test_exists_at_head, head_eval.repo_dir, head_eval.head_sha),
        cited_test_exists=functools.partial(cited_test_exists, *diff_range),
        bare_test_nodes=functools.partial(bare_test_nodes, *diff_range),
        deleted_or_renamed_paths=deleted_or_renamed,
        is_code_name=functools.partial(resolves_to_source_code_name, head_eval.repo_dir, head_eval.head_sha),
    )
    evaluated = evaluate_boxes(issue_state.boxes, evidence, issue_state.earlier_met)
    unmet = tuple((str(box["text"]), str(box["reason"])) for box in evaluated if not box["met"])
    record = asked_criteria_note._counted_record(record, issue_state, head_eval.head_sha, unmet)
    return AcceptanceOutcome(UNMET if _code_can_meet(unmet) else MET, record, unmet)


def check_approved_head(rt: _LoopRuntime, state: loop_state._ReviewLoopState) -> AcceptanceOutcome:
    if rt.effective_dry_run:
        return AcceptanceOutcome(NOT_APPLICABLE)
    issue_state = asked_issue_state(rt.context, rt.github, _pr_number_of(state))
    if isinstance(issue_state, AcceptanceOutcome):
        return issue_state
    target, head_sha = state.resolved_target, state.reviewed_head_sha
    if target is None or not head_sha:
        return AcceptanceOutcome(FAILED, failure="the approved head is not resolved")
    target = with_pull_request_base(target, rt.github, _pr_number_of(state), rt.repo_dir, rt.target_branch)
    if isinstance(target, AcceptanceOutcome):
        return target
    issue_state = asked_on(rt.context, issue_state, target.base_branch)
    state.resolved_target, criteria = target, issue_state.criteria
    record = covering_record(rt, state, criteria, head_sha)
    if record is None:
        judged = _judge_head(rt, target, criteria, head_sha)
        if isinstance(judged, AcceptanceReplyFailure):
            return AcceptanceOutcome(FAILED, failure=judged.cause)
        record = acceptance_record(head_sha, criteria, judged)
    ci_green = ci_status_is_green(state.last_ci_status) and not state.tests_failed
    head_eval = HeadEvalContext(rt.repo_dir, state.effective_base_branch, head_sha, ci_green)
    return evaluate_record_at_head(record, issue_state, head_eval)


def clear_unmet_on_new_head(state: loop_state._ReviewLoopState) -> None:
    state.acceptance_unmet = ()
    state.carried_rows = [row for row in state.carried_rows if not row.id.startswith(f"{ACCEPTANCE_FINDING_PREFIX}-")]


def drop_stale_unmet(state: loop_state._ReviewLoopState) -> None:
    record = state.acceptance_record
    target = getattr(state, "resolved_target", None)
    head = getattr(state, "reviewed_head_sha", None) or (target.head_sha if target is not None else None)
    if record is None or not head or head in (record.get("head_sha"), record.get(COVERS_HEAD_KEY)):
        return
    clear_unmet_on_new_head(state)


def unmet_findings(iteration: int, unmet: Sequence[tuple[str, str]]) -> list[FindingRow]:
    return [
        FindingRow(
            id=f"{ACCEPTANCE_FINDING_PREFIX}-{iteration:03d}-{number}",
            severity="important",
            path="",
            line=None,
            reviewers=(),
            summary=f"Acceptance criterion unmet: {criterion}",
            recommendation=f"Change the code so the diff meets this criterion. Acceptance check: {reason}",
        )
        for number, (criterion, reason) in enumerate(_code_can_meet(unmet), start=1)
    ]


def acceptance_halt_reasons(state: loop_state._ReviewLoopState) -> list[str]:
    if state.consensus_reached:
        return []
    unmet = getattr(state, "acceptance_unmet", ())
    return [f"Acceptance criterion unmet: {criterion}: {reason}" for criterion, reason in unmet]


def acceptance_consensus_fields(state: loop_state._ReviewLoopState) -> dict[str, Any]:
    # why: finalize also runs on partial loop states that predate the acceptance fields
    record, failure = getattr(state, "acceptance_record", None), getattr(state, "acceptance_failure", None)
    fields: dict[str, Any] = {}
    if record is not None:
        fields[ACCEPTANCE_RECORD_KEY] = record
    if failure:
        fields[ACCEPTANCE_FAILURE_KEY] = failure
    if not state.consensus_reached and (getattr(state, "acceptance_unmet", ()) or failure):
        fields["halt_kind"] = "resourcing" if read_quota_stop(failure) is not None else "code_defect"
    return fields


def _withdraw_consensus_for_unmet(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState, outcome: AcceptanceOutcome
) -> loop_state._IterationExit:
    state.consensus_reached, state.ensemble_verdict = False, ConsensusVerdict.CHANGES_REQUESTED
    state.acceptance_record, state.acceptance_unmet = outcome.record, outcome.unmet
    state.blockers.append(_unmet_words(_code_can_meet(outcome.unmet)))
    handed_over = _unmet_words(outcome.unmet, "; handing them to the resolver")
    rt.context.log(asked_criteria_note._unmet_line(handed_over, outcome.record))
    return loop_state._IterationExit(False)


def _halt_on_failed_check(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState, failure: str
) -> loop_state._IterationExit:
    state.consensus_reached, state.ensemble_verdict = False, ConsensusVerdict.FAILED
    state.acceptance_failure = failure
    state.infra_error = f"acceptance check failed: {failure}"
    if read_quota_stop(failure) is not None:
        number, agent, model = len(state.reviewers) + 1, container_agent(rt.context), rt.context.model
        state.reviewers.append(
            ReviewerResult(
                number, agent, model, ReviewerStatus.FAILED, None, ReviewCounts(), (), "", failure_reason=failure
            )
        )
    return loop_state._IterationExit(
        True, f"[Review Loop] Halting review loop without consensus: acceptance check failed: {failure}"
    )


def evaluate_exit_with_acceptance(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState, iteration_breached: bool, iteration_timer: Any
) -> loop_state._IterationExit:
    exit_decision = _evaluate_iteration_exit(rt, state, iteration_breached, iteration_timer)
    if not state.consensus_reached:
        return exit_decision
    outcome = check_approved_head(rt, state)
    if outcome.status == FAILED:
        return _halt_on_failed_check(rt, state, outcome.failure or "no cause was reported")
    if outcome.status == UNMET:
        withdrawn = _withdraw_consensus_for_unmet(rt, state, outcome)
        return loop_state._budget_breach_exit(state, iteration_timer) if iteration_breached else withdrawn
    if outcome.status == MET:
        state.acceptance_record, state.acceptance_unmet = outcome.record, ()
        rt.context.log(asked_criteria_note._result_line(outcome.record, outcome.unmet, state.reviewed_head_sha))
    return exit_decision
