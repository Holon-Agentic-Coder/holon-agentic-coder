from __future__ import annotations

import dataclasses
import functools
import os
import shutil
from collections.abc import Callable
from typing import Any, NamedTuple

from sandbox_executor.budgets import resolve_review_ci_wait_seconds
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci import _wait_for_ci_registration, probe_ci_checks
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.github.ci_wait_timing import _gh_timing_lookup
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.review import records
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.local_tests import _ReviewTestGate
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import DispositionRecorder
from sandbox_executor.flow.review.targeted_local_tests import _iteration_test_run
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.review_convergence import convergence_signal
from sandbox_executor.review_ensemble import ConsensusVerdict, ReviewerResult
from sandbox_executor.review_ensemble_parallel import DEFAULT_REVIEWER_CONCURRENCY
from sandbox_executor.review_report import FindingRow, collect_review_data, finding_signature

_CONSENSUS_PASSTHROUGH_KEYS = (
    "mergeability",
    "ci_checks",
    "ci_wait",
    "trailers",
    "findings",
    "severity",
    "ensemble_verdict",
    "reviewers",
    "review_data",
    "dispositions",
    "no_convergence",
)


class _ConsensusMetadata(NamedTuple):
    agent: str
    model: str
    ensemble_size: int
    base_branch: str
    intent_data: dict[str, Any]
    target_commit: str
    approval_fingerprint: str | None
    consensus_status: str


class _LoopResultInputs(NamedTuple):
    review_target: str
    consensus_status: str
    approval_score: float
    consensus_data: dict[str, Any]
    gates: dict[str, Any]
    posting_res: dict[str, Any]
    post_error: str | None
    calibration_freshness: Any
    effective_dry_run: bool
    remaining_findings: list[FindingRow]
    counted_iterations: int | None = None


@dataclasses.dataclass
class _LoopRuntime:
    context: FlowContext
    repo_dir: str
    review_target: str
    target_branch: str
    effective_dry_run: bool
    github: GitForge
    proxy_env: dict[str, str]
    test_gate: _ReviewTestGate
    ci_seams: CiInspectionInputs
    recorder: DispositionRecorder
    exec_file: str
    run_ensemble_fn: Callable[..., list[ReviewerResult]] | None
    run_resolver_fn: Callable[..., Any] | None
    ensemble_size: int
    resolver_enabled: bool
    noise_rerun_enabled: bool
    iteration_budget_seconds: float | None
    clock: Callable[[], float]
    pr_text: tuple[str, str]
    skip_post: bool
    auto_pr: bool
    reviewer_concurrency: int = DEFAULT_REVIEWER_CONCURRENCY
    counted_passes: int = 0
    run_acceptance_check_fn: Callable[..., dict[str, Any]] | None = None
    held_back_rerun_iteration: int | None = None


def _iteration_convergence(state: _ReviewLoopState) -> dict[str, Any]:
    signatures = [
        finding_signature(f.severity, f.path, f.line, f.summary) for f in collect_review_data(state.reviewers).findings
    ]
    # why: prev_finding_sigs is the resolver input, which drops re-raised rejected nits; count those as repeated.
    previous = state.prev_finding_sigs | state.rejected_history.keys()
    signal = convergence_signal(
        state.iteration, signatures, previous, state.prev_head_sha, state.reviewed_head_sha or ""
    )
    return dataclasses.asdict(signal)


def _build_iteration_action_record(
    state: _ReviewLoopState,
    review_target: str,
    findings_context: str,
    action_id: str,
    execution_id: str,
) -> dict[str, Any]:
    return {
        "action_id": action_id,
        "execution_id": execution_id,
        "action": f"Review Loop iteration {state.iteration} evaluation for {review_target}",
        "category": "code",
        "target": review_target,
        "outcome": "success" if state.ensemble_verdict is ConsensusVerdict.APPROVED else "failure",
        "entry_type": "action",
        "action_origin": "pr_review",
        "review_severity": state.severity if state.severity in ("critical", "important", "nit") else None,
        "review_iteration": state.iteration,
        "review_finding_ids": state.finding_ids if state.finding_ids else None,
        "review_convergence": _iteration_convergence(state),
        **_iteration_test_run(state.last_ci_status),
        "labels": ["review", "review-loop", f"iteration-{state.iteration}"],
        "error_context": (
            records._bounded_error_context(findings_context) if (state.finding_ids or state.infra_error) else None
        ),
        "created_at": utc_now_z(),
    }


def _merged_pr_result(
    review_target: str, iteration: int, last_label: int, pr_number: int | None, passes: int = 0
) -> dict[str, Any]:
    return {
        "target": review_target,
        "approved": True,
        "merged": True,
        "ready_for_maintainer_merge": False,
        "consensus": {
            "approved": True,
            "score": 1.0,
            "iterations": iteration,
            "passes": passes,
            "max_review_iterations": last_label,
            "status": "merged",
        },
        "halted_for_human": False,
        "human_merge_gate_enforced": False,
        "mergeability": {
            "mergeable": "UNKNOWN",
            "merge_state_status": "UNKNOWN",
            "is_dirty": False,
            "source": "github_cli",
            "pr_number": pr_number,
            "pr_state": "MERGED",
        },
        "ci_checks": {},
        "trailers": "",
        "total_iterations": iteration,
        "max_iterations": last_label,
        "findings": [],
        "severity": "clean",
        "reviewers": [],
        "posting": {"skipped": True, "reason": "pr_already_merged"},
        "pr": {
            "success": True,
            "skipped": True,
            "action": "merged",
            "reason": "pr_already_merged",
            "pr_number": pr_number,
            "state": "MERGED",
        },
    }


def _build_ci_seams(
    rt_args: tuple[str, str, dict[str, str], GitForge, _ReviewTestGate],
    timing: tuple[float | None, float, float | None, Callable[[], float], Callable[[float], None]],
    defer_ci_settle: bool,
) -> CiInspectionInputs:
    repo_dir, review_target, proxy_env, github, test_gate = rt_args
    ci_reg_timeout, ci_poll_interval, ci_wait_budget, clock, sleep = timing
    wait_budget = resolve_review_ci_wait_seconds(os.environ, ci_wait_budget)
    probe_ci = functools.partial(probe_ci_checks, repo_dir, review_target, proxy_env=proxy_env, github=github)
    # why: without a gh binary the timing lookup could only fail, so the wait skips it and starts no process
    check_timing = _gh_timing_lookup(repo_dir, proxy_env) if shutil.which("gh") else None
    ci_policy = CiWaitPolicy(wait_budget, ci_poll_interval, clock=clock, sleep=sleep, check_timing=check_timing)
    return CiInspectionInputs(
        repo_dir,
        review_target,
        proxy_env,
        github,
        test_gate,
        ci_policy,
        probe_ci,
        _wait_for_ci_registration,
        True,
        ci_reg_timeout,
        ci_poll_interval,
        clock,
        sleep,
        defer_ci_settle=defer_ci_settle,
    )
