from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from sandbox_executor.flow.admission_lock import AdmissionLockError, _live_runner_worktrees
from sandbox_executor.flow.admission_order import older_waiter_flows
from sandbox_executor.flow.admission_state import BlockedBy
from sandbox_executor.flow.base_files import base_branch_name, list_base_files
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.merge import GhRunner
from sandbox_executor.flow.in_flight import (
    AdmissionUnavailable,
    BlockedWaiter,
    GitRunner,
    InFlightFlow,
    discover_in_flight_flows,
    local_blocked_waiters,
    other_checkpoints,
    read_plan_touch_set,
    root_intent,
)
from sandbox_executor.flow.in_flight_liveness import (
    FOUND_LOCALLY,
    BlockerProvenance,
    ProcessCommands,
    RunnerEvidence,
    fetch_origin,
    flows_in_flight,
    host_process_commands,
    remote_branches,
)
from sandbox_executor.flow.whole_tree_ratchets import WholeTreeRatchets, load_whole_tree_ratchets
from sandbox_executor.flow.worktree_checkpoints import WorktreeCheckpoint
from sandbox_executor.git_paths import GENERATED_PATHS
from sandbox_executor.touch_set import TouchSet
from sandbox_executor.touch_set_overlap import TouchSetOnBase, changed_files_overlap, declared_overlap

KeptFlow = tuple[InFlightFlow, BlockerProvenance]

_LOW_RISK_SUFFIX = ".md"
_LOW_RISK_CLASS = "low-risk"
_STRICT_CLASS = "strict"


def _is_low_risk_path(path: str) -> bool:
    return path.endswith(_LOW_RISK_SUFFIX) or path in GENERATED_PATHS


@dataclass(frozen=True)
class AdmissionConflict:
    label: str
    files: tuple[str, ...]
    paths: tuple[str, ...] = field(default=(), compare=False)
    provenance: BlockerProvenance | None = field(default=None, compare=False)
    direct_files: tuple[str, ...] = field(default=(), compare=False)
    ratchet_files: tuple[str, ...] = field(default=(), compare=False)
    guarded_files: tuple[str, ...] = field(default=(), compare=False)

    @property
    def overlap_class(self) -> str:
        if self.ratchet_files or self.guarded_files or not all(_is_low_risk_path(path) for path in self.files):
            return _STRICT_CLASS
        return _LOW_RISK_CLASS

    def to_dict(self) -> dict[str, Any]:
        return {"flow": self.label, "files": list(self.files), "class": self.overlap_class}


@dataclass(frozen=True)
class AdmissionDecision:
    admitted: bool
    conflicts: tuple[AdmissionConflict, ...] = ()
    reason: str | None = None
    overridden: bool = False
    blocked_by: tuple[BlockedBy, ...] = ()
    superseded_pull_requests: tuple[int, ...] = ()
    deferred_overlaps: tuple[AdmissionConflict, ...] = ()
    refusal_kind: str | None = None

    def deferred_overlap_lines(self) -> list[str]:
        return [
            f"deferred {conflict.overlap_class} overlap with {conflict.label} on {', '.join(conflict.files)}"
            for conflict in self.deferred_overlaps
        ]

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "admission_reason": self.reason,
        }
        if self.superseded_pull_requests:
            payload["superseded_pull_requests"] = list(self.superseded_pull_requests)
        if self.deferred_overlaps:
            payload["deferred_overlaps"] = [conflict.to_dict() for conflict in self.deferred_overlaps]
        if self.refusal_kind is not None:
            payload["admission_refusal_kind"] = self.refusal_kind
            payload["retryable"] = True
        return payload


def _conflict(
    own: TouchSet,
    flow: InFlightFlow,
    base_files: frozenset[str],
    ratchets: WholeTreeRatchets | None = None,
) -> AdmissionConflict | None:
    # why: an open pull request is judged by its diff, never by its planned touch set
    if flow.changed_files is not None:
        direct = changed_files_overlap(own, flow.changed_files, base_files)
        ratchet_files, guarded_files = (
            ratchets.changed_files_overlap_parts(own, flow.changed_files, base_files)
            if ratchets is not None
            else ((), ())
        )
    elif flow.declared is not None:
        direct = declared_overlap(own, flow.declared, base_files)
        ratchet_files, guarded_files = (
            ratchets.declared_overlap_parts(own, flow.declared, base_files) if ratchets is not None else ((), ())
        )
    else:
        return None
    files = tuple(sorted({*direct, *ratchet_files, *guarded_files}))
    if not files:
        return None
    return AdmissionConflict(
        flow.label,
        files,
        files,
        direct_files=tuple(direct),
        ratchet_files=ratchet_files,
        guarded_files=guarded_files,
    )


def _all_low_risk(conflicts: Iterable[AdmissionConflict]) -> bool:
    return all(conflict.overlap_class == _LOW_RISK_CLASS for conflict in conflicts)


def refusal(
    context: FlowContext,
    reason: str | None = None,
    conflicts: tuple[AdmissionConflict, ...] = (),
    blocked_by: tuple[BlockedBy, ...] = (),
) -> AdmissionDecision:
    return AdmissionDecision(context.allow_overlap, conflicts, reason, context.allow_overlap, blocked_by)


def _conflict_pairs(
    own: TouchSet,
    flows: list[InFlightFlow],
    base_files: frozenset[str],
    ratchets: WholeTreeRatchets | None = None,
) -> list[tuple[InFlightFlow, AdmissionConflict]]:
    return [(flow, conflict) for flow in flows if (conflict := _conflict(own, flow, base_files, ratchets)) is not None]


def _no_touch_set_reason(plan_branch: str) -> str:
    plan_id = plan_branch.removesuffix("/_").rsplit("/", 1)[-1] or "the active plan"
    return (
        f"the plan row of {plan_id} records no touch set or could not be read; re-plan so the plan declares a "
        "'## Touch Set' section"
    )


def _live_runner_worktrees_if_needed(
    repo_dir: str, candidates: list[InFlightFlow], waiters: list[BlockedWaiter], run_git: GitRunner | None
) -> frozenset[str] | AdmissionUnavailable:
    if not waiters and all(flow.number is not None for flow in candidates):
        return frozenset()
    try:
        return _live_runner_worktrees(repo_dir, run_git)
    except AdmissionLockError as exc:
        return AdmissionUnavailable(str(exc))


def _runner_evidence(
    remote: frozenset[str],
    checkpoints: list[WorktreeCheckpoint],
    lock_holders: frozenset[str],
    process_commands: ProcessCommands | None,
) -> RunnerEvidence:
    execution_branches = {c.plan_branch: c.execution_branch for c in checkpoints if c.execution_branch}
    return RunnerEvidence(remote, execution_branches, lock_holders, process_commands or host_process_commands)


def _flows_and_waiters_in_flight(
    context: FlowContext,
    own_branch: str,
    run_gh: GhRunner | None,
    run_git: GitRunner | None,
    process_commands: ProcessCommands | None,
) -> tuple[list[KeptFlow], list[BlockedWaiter]] | AdmissionUnavailable:
    repo_dir = context.target_worktree
    checkpoints = other_checkpoints(repo_dir, root_intent(own_branch), run_git)
    if isinstance(checkpoints, AdmissionUnavailable):
        return checkpoints
    candidates = discover_in_flight_flows(repo_dir, own_branch, run_gh, checkpoints=checkpoints)
    if isinstance(candidates, AdmissionUnavailable):
        return candidates
    waiters = local_blocked_waiters(repo_dir, checkpoints)
    lock_holders = _live_runner_worktrees_if_needed(repo_dir, candidates, waiters, run_git)
    if isinstance(lock_holders, AdmissionUnavailable):
        return lock_holders
    remote = remote_branches(repo_dir, run_git) if candidates else frozenset[str]()
    if isinstance(remote, AdmissionUnavailable):
        return remote
    evidence = _runner_evidence(remote, checkpoints, lock_holders, process_commands)
    kept = flows_in_flight(repo_dir, candidates, evidence, run_gh)
    live_waiters = [waiter for waiter in waiters if os.path.realpath(waiter.worktree) in lock_holders]
    return kept if isinstance(kept, AdmissionUnavailable) else (kept, live_waiters)


def decide_admission(
    context: FlowContext,
    run_gh: GhRunner | None,
    run_git: GitRunner | None,
    process_commands: ProcessCommands | None = None,
    *,
    own: TouchSet | None = None,
) -> AdmissionDecision:
    fetched = fetch_origin(context.target_worktree, run_git)
    if fetched is not None:
        return refusal(context, reason=f"the remote could not be fetched: {fetched.reason}")
    plan_branch = str(context.plan_branch or "")
    if own is None and plan_branch:
        own = read_plan_touch_set(context.target_worktree, plan_branch)
    if own is None:
        return refusal(context, reason=_no_touch_set_reason(plan_branch))
    own_branch = context.intent_branch or plan_branch
    discovered = _flows_and_waiters_in_flight(context, own_branch, run_gh, run_git, process_commands)
    if isinstance(discovered, AdmissionUnavailable):
        return refusal(context, reason=f"the flows in flight could not be discovered: {discovered.reason}")
    kept, live_waiters = discovered
    blockers, exempted = _without_superseded(context, kept)
    decision = _overlap_decision(context, own, blockers, live_waiters, run_git)
    return replace(decision, superseded_pull_requests=exempted)


def _without_superseded(context: FlowContext, kept: list[KeptFlow]) -> tuple[list[KeptFlow], tuple[int, ...]]:
    superseded = set(context.superseded_pull_requests)
    exempted = {number for flow, _provenance in kept if (number := flow.number) is not None and number in superseded}
    blockers = [(flow, provenance) for flow, provenance in kept if flow.number not in exempted]
    return blockers, tuple(sorted(exempted))


def _overlap_decision(
    context: FlowContext,
    own: TouchSet,
    kept: list[KeptFlow],
    waiters: list[BlockedWaiter],
    run_git: GitRunner | None,
) -> AdmissionDecision:
    flows = [flow for flow, _provenance in kept]
    # why: a failed base listing refuses, so it is never attempted when nothing can overlap
    if not flows and not waiters:
        return AdmissionDecision(admitted=True)
    base_files = list_base_files(context.target_worktree, base_branch_name(context), run_git)
    if isinstance(base_files, AdmissionUnavailable):
        return refusal(context, reason=f"the files of the base branch could not be listed: {base_files.reason}")
    ratchets = load_whole_tree_ratchets(context.target_worktree, base_branch_name(context), base_files, run_git)
    if isinstance(ratchets, AdmissionUnavailable):
        return refusal(context, reason=f"the whole-tree ratchets config could not be loaded: {ratchets.reason}")
    pairs = _conflict_pairs(own, flows, base_files, ratchets)
    # why: low-risk blockers must not hide a strict older waiter, so the waiter pass also runs behind them
    if _all_low_risk(conflict for _flow, conflict in pairs):
        plan_branch = str(context.plan_branch or "")
        older = older_waiter_flows(
            context.admission, plan_branch, TouchSetOnBase(own, base_files, ratchets), flows, waiters
        )
        pairs = [*pairs, *_conflict_pairs(own, older, base_files, ratchets)]
    if not pairs:
        return AdmissionDecision(admitted=True)
    # why: a flow absent from the kept list is an older waiter, found only as a checkpoint in a local worktree
    conflicts = tuple(
        replace(
            conflict,
            provenance=next(
                (provenance for known, provenance in kept if known is flow),
                BlockerProvenance(flow.plan_branch, FOUND_LOCALLY),
            ),
        )
        for flow, conflict in pairs
    )
    return _decision_for(context, pairs, conflicts)


def _decision_for(
    context: FlowContext, pairs: list[tuple[InFlightFlow, AdmissionConflict]], conflicts: tuple[AdmissionConflict, ...]
) -> AdmissionDecision:
    # why: a deferred overlap needs no --allow-overlap override, so no override row is written for it
    if _all_low_risk(conflicts):
        return AdmissionDecision(admitted=True, deferred_overlaps=conflicts)
    blocked_by = tuple(BlockedBy(f.kind, c.paths, f.number, f.head, f.plan_branch, f.worktree) for f, c in pairs)
    return refusal(context, conflicts=conflicts, blocked_by=blocked_by)
