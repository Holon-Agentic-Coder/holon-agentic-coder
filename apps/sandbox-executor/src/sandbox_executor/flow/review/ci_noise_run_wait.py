from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_failure_detail import parse_run_id, short_sha
from sandbox_executor.flow.github.ci_head_checks import CANCELLED_CONCLUSIONS
from sandbox_executor.flow.github.ci_policy import _is_pending
from sandbox_executor.flow.github.ci_wait import _initial_poll_interval, next_poll_interval
from sandbox_executor.flow.review.ci_failure_routing import _failed_runs_from_status
from sandbox_executor.flow.review.ci_inspection import CiInspection, CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.delta_review import current_decision


def _cancelled_run_ids(ci_status: Mapping[str, Any]) -> list[str]:
    cancelled = (run for run in _failed_runs_from_status(ci_status) if run.conclusion in CANCELLED_CONCLUSIONS)
    return list(dict.fromkeys(run.run_id for run in cancelled if run.run_id))


def _reported_checks(ci_status: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [check for check in ci_status.get("checks") or [] if isinstance(check, dict)]


def _jobs_still_running(ci_status: Mapping[str, Any], run_ids: Sequence[str]) -> list[dict[str, Any]]:
    checks = _reported_checks(ci_status)
    return [check for check in checks if _is_pending(check) and parse_run_id(check.get("link")) in run_ids]


def _reports_every_run(ci_status: Mapping[str, Any], run_ids: Sequence[str]) -> bool:
    # why: a probe that fell back to local tests or lost the run must not read as "the run ended" and approve the head
    if ci_status.get("source") != "github_cli":
        return False
    return {parse_run_id(check.get("link")) for check in _reported_checks(ci_status)}.issuperset(run_ids)


def _poll_until_runs_end(
    inputs: CiInspectionInputs, run_ids: Sequence[str], ci_status: dict[str, Any]
) -> dict[str, Any]:
    policy = inputs.ci_policy
    start = policy.clock()
    deadline = start + max(0.0, policy.budget_seconds)
    interval = _initial_poll_interval(policy)
    while _jobs_still_running(ci_status, run_ids):
        remaining = deadline - policy.clock()
        if remaining <= 0:
            break
        policy.sleep(min(interval, remaining))
        interval = next_poll_interval(interval, policy.ceiling)
        probed = inputs.probe_ci()
        if _reports_every_run(probed, run_ids):
            ci_status = probed
    if inputs.iteration_timer is not None:
        # why: the CI wait has its own budget, so it is not charged to the iteration
        inputs.iteration_timer.credit(max(0.0, policy.clock() - start))
    return ci_status


def _await_cancelled_runs_end(context: FlowContext, inputs: CiInspectionInputs, ci: CiInspection) -> CiInspection:
    cancelled_run_ids = _cancelled_run_ids(ci.ci_status)
    running = _jobs_still_running(ci.ci_status, cancelled_run_ids)
    if not running:
        return ci
    waited_run_ids = [run_id for run_id in cancelled_run_ids if _jobs_still_running(ci.ci_status, [run_id])]
    head = short_sha(current_decision(context).head or inputs.review_target)
    noise = f"[Review Loop] CI noise (cancelled run) on {head}"
    runs = ", ".join(waited_run_ids)
    context.log(f"{noise}: waiting for run {runs} to end before its rerun ({len(running)} job(s) still running).")
    ci_status = _poll_until_runs_end(inputs, waited_run_ids, ci.ci_status)
    unfinished = _jobs_still_running(ci_status, waited_run_ids)
    if unfinished:
        context.log(
            f"{noise}: run {runs} still running after {inputs.ci_policy.budget_seconds:g}s "
            f"({len(unfinished)} job(s)); attempting its rerun."
        )
    return inspect_ci(inputs, context, initial_status=ci_status, reset_ci_wait=True)
