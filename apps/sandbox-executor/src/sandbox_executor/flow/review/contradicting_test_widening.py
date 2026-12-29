from __future__ import annotations

import dataclasses
import json
import os
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from sandbox_executor.flow import in_flight
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.background_code_state import same_code_state
from sandbox_executor.flow.review.handed_on_patch import _hand_on_patch, _take_back_handed_on_patch
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.out_of_touch_set_rounds import _widening_limit_refusal
from sandbox_executor.flow.review.plan_correction_facts import _plan_correction_facts, _PlanCorrectionFacts
from sandbox_executor.flow.review.pre_resolver_scope_filter import pre_resolver_out_of_scope_request
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.resolver_partial_edits import _saved_fix_record
from sandbox_executor.flow.review.widen_decision import review_widen_decision
from sandbox_executor.out_of_touch_set_evidence import (
    CONTRADICTING_TEST_PROOF_FILE,
    CONTRADICTING_TEST_PROOF_VERSION,
    CONTRADICTING_TEST_REASON,
    OutOfTouchSetRequest,
    WidenDecision,
    is_test_file_path,
    prior_expansion_paths,
)
from sandbox_executor.ref_names import lineage_root
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.touch_set import TouchSet, entry_matches

_ROUND_WIDENINGS_ATTR = "_review_round_widenings"

type _WidenTouchSet = Callable[
    [_LoopRuntime, _ReviewLoopState, OutOfTouchSetRequest, WidenDecision, _PlanCorrectionFacts], str | None
]


@dataclasses.dataclass(frozen=True)
class _FailedPass:
    findings: Sequence[FindingRow]
    iteration: int
    outcome: ResolverOutcome
    patch_before: str = ""


@dataclasses.dataclass(frozen=True)
class _ProvenWidening:
    request: OutOfTouchSetRequest
    decision: WidenDecision
    facts: _PlanCorrectionFacts
    refusals: tuple[str, ...]


def _round_widenings(context: FlowContext, iteration: int) -> int:
    recorded = getattr(context, _ROUND_WIDENINGS_ATTR, None)
    return recorded[1] if isinstance(recorded, tuple) and recorded[0] == iteration else 0


def _count_round_widening(context: FlowContext, iteration: int) -> None:
    counted = _round_widenings(context, iteration) + 1
    setattr(context, _ROUND_WIDENINGS_ATTR, (iteration, counted))


def _read_proof(repo_dir: str) -> dict[str, Any]:
    try:
        with open(os.path.join(repo_dir, CONTRADICTING_TEST_PROOF_FILE), encoding="utf-8") as handle:
            proof = json.load(handle)
    except (OSError, ValueError):
        return {}
    return proof if isinstance(proof, dict) else {}


def _recorded_files(repo_dir: str, iteration: int, head_sha: str) -> tuple[str, ...]:
    proof = _read_proof(repo_dir)
    if proof.get("version") != CONTRADICTING_TEST_PROOF_VERSION or proof.get("iteration") != iteration:
        return ()
    files, proven_head = proof.get("files"), proof.get("head_sha")
    if not isinstance(files, list) or not all(isinstance(path, str) and is_test_file_path(path) for path in files):
        return ()
    # why: the local tip can be ahead of the reviewed head by ledger commits that were not pushed yet.
    if not isinstance(proven_head, str) or not same_code_state(repo_dir, proven_head, head_sha):
        return ()
    return tuple(dict.fromkeys(files))


def _outside(effective: TouchSet | None, paths: Iterable[str]) -> tuple[str, ...]:
    entries = effective.entries if effective is not None else ()
    return tuple(path for path in paths if not any(entry_matches(entry, path) for entry in entries))


def _widening_unavailable(rt: _LoopRuntime, facts: _PlanCorrectionFacts) -> str | None:
    if rt.effective_dry_run or rt.context.skip_push:
        return "touch-set widening unavailable: this run neither writes nor pushes ledger rows"
    if not rt.context.execution_branch or not facts.rows:
        return "touch-set widening unavailable: no plan row on the execution branch to correct"
    return None


def _holds(flow: in_flight.InFlightFlow, path: str) -> bool:
    declared = flow.declared.entries if flow.declared is not None else ()
    return path in (flow.changed_files or ()) or any(entry_matches(entry, path) for entry in declared)


def _other_flows(repo_dir: str, own_branch: str) -> list[in_flight.InFlightFlow] | in_flight.AdmissionUnavailable:
    checkpoints = in_flight.other_checkpoints(repo_dir, lineage_root(own_branch))
    if isinstance(checkpoints, in_flight.AdmissionUnavailable):
        return checkpoints
    flows = in_flight.discover_in_flight_flows(repo_dir, own_branch, None, None, checkpoints)
    if isinstance(flows, in_flight.AdmissionUnavailable):
        return flows
    # why: discovery drops a local flow that has a pull request, but such a flow can still change its whole touch set.
    local = [flow for flow in in_flight.local_in_flight_flows(repo_dir, checkpoints) if flow not in flows]
    return [*flows, *local]


def _held_refusals(rt: _LoopRuntime, paths: Sequence[str]) -> dict[str, str]:
    if not paths:
        return {}
    flows = _other_flows(rt.context.target_worktree, str(rt.context.execution_branch))
    if isinstance(flows, in_flight.AdmissionUnavailable):
        return dict.fromkeys(paths, f"the files held by other flows could not be read: {flows.reason}")
    refusals: dict[str, str] = {}
    for flow in flows:
        if flow.changed_files is None and flow.declared is None:
            refusals.update(dict.fromkeys(paths, f"the touch set of {flow.label} could not be read"))
    # why: a known holder is the more useful reason, so it replaces the reason of an unreadable one.
    refusals.update({path: f"it is held by {flow.label}" for flow in flows for path in paths if _holds(flow, path)})
    return refusals


def _single_file_refusal(rt: _LoopRuntime, facts: _PlanCorrectionFacts, path: str) -> str | None:
    request = OutOfTouchSetRequest((path,), (), (), ())
    prior = prior_expansion_paths(facts.rows)
    decision = review_widen_decision(rt.context.intent_data or {}, request, facts.effective, prior, frozenset({path}))
    return decision.reason if decision.action == "halt" else None


def _refusals_by_file(
    rt: _LoopRuntime, iteration: int, facts: _PlanCorrectionFacts, proven: Sequence[str]
) -> dict[str, str]:
    unavailable = _widening_unavailable(rt, facts) or _widening_limit_refusal(_round_widenings(rt.context, iteration))
    if unavailable:
        return dict.fromkeys(proven, unavailable)
    refusals = {path: refusal for path in proven if (refusal := _single_file_refusal(rt, facts, path))}
    return refusals | _held_refusals(rt, [path for path in proven if path not in refusals])


def _request_of(findings: Sequence[FindingRow], paths: tuple[str, ...]) -> OutOfTouchSetRequest:
    by_path = {row.path: row.id for row in findings}
    reasons = tuple((path, by_path.get(path, findings[0].id)) for path in paths)
    return OutOfTouchSetRequest(paths, tuple(dict.fromkeys(finding_id for _path, finding_id in reasons)), reasons, ())


def _proven_widening(rt: _LoopRuntime, failed: _FailedPass, head_sha: str) -> _ProvenWidening | None:
    recorded = _recorded_files(rt.context.repo_dir, failed.iteration, head_sha)
    if not recorded or not failed.findings:
        return None
    facts = _plan_correction_facts(rt, head_sha)
    proven = _outside(facts.effective, recorded)
    if not proven:
        return None
    refused = _refusals_by_file(rt, failed.iteration, facts, proven)
    added = tuple(path for path in proven if path not in refused)
    decision = WidenDecision("widen" if added else "halt", added, CONTRADICTING_TEST_REASON, added)
    refusals = tuple(
        f"{path} ({CONTRADICTING_TEST_REASON}) is not added to the touch set: {reason}"
        for path, reason in refused.items()
    )
    return _ProvenWidening(_request_of(failed.findings, added), decision, facts, refusals)


def _decide_request(
    rt: _LoopRuntime, iteration: int, request: OutOfTouchSetRequest, head_sha: str, facts: _PlanCorrectionFacts
) -> tuple[WidenDecision, str | None]:
    proven = frozenset(_recorded_files(rt.context.repo_dir, iteration, head_sha))
    prior = prior_expansion_paths(facts.rows)
    decision = review_widen_decision(rt.context.intent_data or {}, request, facts.effective, prior, proven)
    if decision.action == "halt":
        return decision, decision.reason
    if unavailable := _widening_unavailable(rt, facts):
        return decision, unavailable
    held = _held_refusals(rt, decision.proven_paths)
    return decision, "; ".join(f"{path}: {reason}" for path, reason in held.items()) or None


def _pre_resolver_refusal(
    rt: _LoopRuntime, findings: Sequence[FindingRow], effective: TouchSet
) -> tuple[OutOfTouchSetRequest, str] | None:
    request = pre_resolver_out_of_scope_request(findings, effective)
    if request is None:
        return None
    intent = rt.context.intent_data or {}
    # why: prior expansions stay empty here so an already-tried widening falls through to the post-dispatch path.
    decision = review_widen_decision(intent, request, effective, frozenset())
    if decision.action != "halt":
        return None
    provable = frozenset(path for path in request.paths if is_test_file_path(path))
    # why: only a resolver pass can prove a test file, so a file it may prove is decided after that pass.
    if provable and review_widen_decision(intent, request, effective, frozenset(), provable).action != "halt":
        return None
    return request, decision.reason


def _error_unless_widened(
    rt: _LoopRuntime, state: _ReviewLoopState, failed: _FailedPass, widen_touch_set: _WidenTouchSet
) -> str | None:
    target, error = state.resolved_target, failed.outcome.error or ""
    widening = None if rt.effective_dry_run or target is None else _proven_widening(rt, failed, target.head_sha)
    if widening is None or target is None:
        return error
    refusals = widening.refusals
    if widening.decision.paths_to_add:
        failure = widen_touch_set(rt, state, widening.request, widening.decision, widening.facts)
        if failure is None:
            _count_round_widening(rt.context, failed.iteration)
            _hand_on_patch(rt.context, target.head_branch, failed.patch_before, failed.outcome)
            for refusal in refusals:
                rt.context.log(f"[Review Loop] {refusal}.")
            return None
        refusals = (*refusals, failure)
    return "; ".join((*refusals, error))


def _advance_after_failed_carried_pass(
    rt: _LoopRuntime, state: _ReviewLoopState, iteration: int, widen_touch_set: _WidenTouchSet
) -> Callable[[ResolverOutcome], tuple[ReviewTarget | None, str]]:
    patch_before = _saved_fix_record(rt.context)

    def advance(outcome: ResolverOutcome) -> tuple[ReviewTarget | None, str]:
        failed = _FailedPass(state.carried_rows, iteration, outcome, patch_before)
        error = _error_unless_widened(rt, state, failed, widen_touch_set)
        if error is None:
            return state.resolved_target, ""
        _take_back_handed_on_patch(rt.context)
        return None, error

    return advance
