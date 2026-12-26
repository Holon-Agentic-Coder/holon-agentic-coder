from __future__ import annotations

import contextlib
import functools
import json
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    AcceptanceReplyFailure,
    CriterionVerdict,
    acceptance_record,
    acceptance_record_reusable,
    acceptance_request,
    criteria_verdicts,
    unmet_criteria,
)
from sandbox_executor.flow.conflict_resolver_role import _transport_file
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.dispatch import _dispatch_role
from sandbox_executor.flow.github.adapter import parse_gh_json
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.issue_criteria import (
    asked_criteria,
    collect_issue_boxes,
    intent_criteria,
    issue_attestations,
    pull_request_is_merged,
    resolve_issue_number,
)
from sandbox_executor.flow.review import loop_state
from sandbox_executor.flow.review.acceptance_verdict import open_for_person_criteria
from sandbox_executor.flow.review.approval_fingerprint import (
    approval_fingerprint_of,
    fingerprints_match,
    is_bookkeeping_only_move,
)
from sandbox_executor.flow.review.ci_unchanged_guard import _evaluate_iteration_exit
from sandbox_executor.flow.review.container_agent import container_agent
from sandbox_executor.flow.review.ensemble import _review_base_ref
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.verdict import ConsensusVerdict
from sandbox_executor.git_repository import GitCommandError
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_request import build_scoped_diff
from sandbox_executor.review_target import ReviewTarget

NOT_APPLICABLE = "not_applicable"
MET = "met"
UNMET = "unmet"
FAILED = "failed"
ACCEPTANCE_STATUSES = (NOT_APPLICABLE, MET, UNMET, FAILED)
ACCEPTANCE_FAILURE_KEY = "acceptance_failure"
COVERS_HEAD_KEY = "covers_head_sha"
ACCEPTANCE_FINDING_PREFIX = "ACC"
_CONTAINER_TRANSPORT = "/tmp/review_result.json"
_ISSUE_FIELDS = "body,comments"


@dataclass(frozen=True)
class AcceptanceOutcome:
    status: str
    record: dict[str, Any] | None = None
    unmet: tuple[tuple[str, str], ...] = ()
    failure: str | None = None

    def __post_init__(self) -> None:
        if self.status not in ACCEPTANCE_STATUSES:
            raise ValueError(f"unknown acceptance status {self.status!r}")


def _issue_data(github: GitForge, number: int) -> dict[str, Any] | str:
    unreadable = f"linked issue #{number} could not be read"
    if not github.available:
        return f"{unreadable}: the GitHub CLI is unavailable"
    try:
        proc = github.gh(["issue", "view", str(number), "--json", _ISSUE_FIELDS])
    except (OSError, ValueError) as exc:
        return f"{unreadable}: {type(exc).__name__}"
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    return data if isinstance(data, dict) else f"{unreadable} (gh exit code {proc.returncode})"


def asked_criteria_for(context: FlowContext, github: GitForge, pr_number: str = "") -> list[str] | AcceptanceOutcome:
    number = resolve_issue_number(context)
    if number is None:
        return AcceptanceOutcome(NOT_APPLICABLE)
    issue = _issue_data(github, number)
    if isinstance(issue, str):
        return AcceptanceOutcome(FAILED, failure=issue)
    # why: a ticked box an earlier merged pull request attests is not judged against this diff, as at the gate
    attested, _unconfirmed = issue_attestations(issue, pr_number, functools.partial(pull_request_is_merged, github))
    boxes = asked_criteria(collect_issue_boxes(issue), intent_criteria(context), attested)
    return [str(box["text"]) for box in boxes]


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


def record_head_covers(context: FlowContext, repo_dir: str) -> Callable[[str, str], bool]:
    base_branch = str(review_consensus(context).get("base_branch") or context.target_branch)
    return functools.partial(_head_covers, repo_dir, base_branch)


def covering_record(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState, criteria: Sequence[str], head_sha: str
) -> dict[str, Any] | None:
    covers = record_head_covers(rt.context, rt.repo_dir)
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
        return {"status": FAILED, "cause": result.get("cause") or f"the container exited with code {exit_code}"}
    return result


def judged_result(
    result: Any, criteria: Sequence[str], head_sha: str
) -> tuple[CriterionVerdict, ...] | AcceptanceReplyFailure:
    if not isinstance(result, dict):
        return AcceptanceReplyFailure("the acceptance check returned no result")
    if result.get("status") != "ok":
        status = result.get("status")
        return AcceptanceReplyFailure(str(result.get("cause") or f"the acceptance check reported status {status!r}"))
    if result.get("head_sha") != head_sha:
        return AcceptanceReplyFailure(f"the check judged head {result.get('head_sha')!r}, not {head_sha!r}")
    return criteria_verdicts(result.get("verdicts"), criteria)


def _judge_head(
    rt: _LoopRuntime, target: ReviewTarget, criteria: Sequence[str], head_sha: str
) -> tuple[CriterionVerdict, ...] | AcceptanceReplyFailure:
    if not criteria:
        return ()
    run_check = rt.run_acceptance_check_fn or dispatch_acceptance_check
    try:
        result = run_check(rt.context, target, list(criteria), rt.target_branch)
    except (OSError, GitCommandError, RuntimeError) as exc:
        return AcceptanceReplyFailure(f"{type(exc).__name__}: {redact_agent_secrets(str(exc))}")
    return judged_result(result, criteria, head_sha)


def _outcome_of(record: dict[str, Any], criteria: Sequence[str], head_sha: str) -> AcceptanceOutcome:
    verdicts = criteria_verdicts(record.get("verdicts"), criteria)
    if isinstance(verdicts, AcceptanceReplyFailure):
        return AcceptanceOutcome(FAILED, failure=verdicts.cause)
    # why: 'not shown by a diff' verdicts never go to the resolver and never count against the iteration cap
    unmet = tuple(unmet_criteria(verdicts))
    if record.get("head_sha") != head_sha:
        record = {**record, COVERS_HEAD_KEY: head_sha}
    return AcceptanceOutcome(UNMET if unmet else MET, record, unmet)


def check_approved_head(rt: _LoopRuntime, state: loop_state._ReviewLoopState) -> AcceptanceOutcome:
    if rt.effective_dry_run:
        return AcceptanceOutcome(NOT_APPLICABLE)
    criteria = asked_criteria_for(rt.context, rt.github, _pr_number_of(state))
    if isinstance(criteria, AcceptanceOutcome):
        return criteria
    target, head_sha = state.resolved_target, state.reviewed_head_sha
    if target is None or not head_sha:
        return AcceptanceOutcome(FAILED, failure="the approved head is not resolved")
    record = covering_record(rt, state, criteria, head_sha)
    if record is None:
        judged = _judge_head(rt, target, criteria, head_sha)
        if isinstance(judged, AcceptanceReplyFailure):
            return AcceptanceOutcome(FAILED, failure=judged.cause)
        record = acceptance_record(head_sha, criteria, judged)
    return _outcome_of(record, criteria, head_sha)


def clear_unmet_on_new_head(state: loop_state._ReviewLoopState) -> None:
    state.acceptance_unmet = ()
    prefix = f"{ACCEPTANCE_FINDING_PREFIX}-"
    state.carried_rows = [row for row in state.carried_rows if not row.id.startswith(prefix)]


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
        for number, (criterion, reason) in enumerate(unmet, start=1)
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
        fields["halt_kind"] = "code_defect"
    return fields


def _withdraw_consensus_for_unmet(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState, outcome: AcceptanceOutcome
) -> loop_state._IterationExit:
    state.consensus_reached, state.ensemble_verdict = False, ConsensusVerdict.CHANGES_REQUESTED
    state.acceptance_record, state.acceptance_unmet = outcome.record, outcome.unmet
    named = "; ".join(f"{criterion} ({reason})" for criterion, reason in outcome.unmet)
    blocker = f"{len(outcome.unmet)} acceptance criteria unmet: {named}"
    state.blockers.append(blocker)
    rt.context.log(f"[Review Loop] Acceptance check: {blocker}; handing them to the resolver.")
    return loop_state._IterationExit(False)


def _halt_on_failed_check(state: loop_state._ReviewLoopState, failure: str) -> loop_state._IterationExit:
    state.consensus_reached, state.ensemble_verdict = False, ConsensusVerdict.FAILED
    state.acceptance_failure = failure
    state.infra_error = f"acceptance check failed: {failure}"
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
        return _halt_on_failed_check(state, outcome.failure or "no cause was reported")
    if outcome.status == UNMET:
        withdrawn = _withdraw_consensus_for_unmet(rt, state, outcome)
        return loop_state._budget_breach_exit(state, iteration_timer) if iteration_breached else withdrawn
    if outcome.status == MET:
        state.acceptance_record, state.acceptance_unmet = outcome.record, ()
        verdicts = criteria_verdicts(
            (outcome.record or {}).get("verdicts"), (outcome.record or {}).get("criteria") or []
        )
        open_items = () if isinstance(verdicts, AcceptanceReplyFailure) else open_for_person_criteria(verdicts)
        if open_items:
            rt.context.log(
                f"[Review Loop] Acceptance check: no unmet criteria at {state.reviewed_head_sha} "
                f"({len(open_items)} open for a person)."
            )
        else:
            rt.context.log(
                f"[Review Loop] Acceptance check: every asked criterion is met at {state.reviewed_head_sha}."
            )
    return exit_decision
