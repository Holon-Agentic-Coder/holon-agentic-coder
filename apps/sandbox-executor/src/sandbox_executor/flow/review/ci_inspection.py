from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NamedTuple

from sandbox_executor.budgets import StageTimer
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci import _ci_green, resolve_ci_registration_timeout
from sandbox_executor.flow.github.ci_failure_detail import DetailLookup, parse_run_id
from sandbox_executor.flow.github.ci_unit_step import (
    _await_child_unit_job,
    _await_unit_rollup,
    _child_head_lacks_unit_job,
    _lists_unit_check,
    _unit_job_required_after_wait,
    _unit_job_rule,
    _unit_rollup_unregistered,
    _UnitJobWait,
    _verify_unit_test_step,
)
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy, CiWaitResult, settle_pending_ci
from sandbox_executor.flow.review.ci_evidence import (
    _apply_guarded_test_evidence,
    _HeadTestGate,
    _mark_local_tests_unmeasured,
)
from sandbox_executor.flow.review.ci_outcome import gate_ci_flags
from sandbox_executor.flow.review.ci_wait_exclusion import _excluded_iteration_ci_wait
from sandbox_executor.flow.review.delta_review import current_decision
from sandbox_executor.flow.telemetry import record_step_timing
from sandbox_executor.review_accounting import count_accounting


@dataclass(frozen=True)
class CiInspectionInputs:
    repo_dir: str
    review_target: str
    proxy_env: dict[str, str]
    github: Any
    test_gate: Any
    ci_policy: CiWaitPolicy
    # why: passed in from the loop module so tests patching loop.probe_ci_checks still intercept them
    probe_ci: Callable[[], dict[str, Any]]
    wait_registration: Callable[..., None]
    pr_allowed: bool
    ci_registration_timeout: float | None
    ci_poll_interval: float
    clock: Callable[[], float]
    sleep: Callable[[float], None]
    iteration_timer: StageTimer | None = None
    reviewer_objected: bool = False
    is_dirty: bool = False
    missing_ref: bool = False
    effective_dry_run: bool = False
    infra_failed: bool = False
    ci_wait: CiWaitResult | None = None
    detail_lookup: DetailLookup | None = None
    rerun_failed: Callable[[str], bool] | None = None
    log_lookup: Callable[[dict[str, Any]], str | None] | None = None
    defer_ci_settle: bool = False


class CiInspection(NamedTuple):
    ci_status: dict[str, Any]
    ci_wait: CiWaitResult | None
    tests_failed: bool
    tests_not_measured: bool
    ci_green: bool | None
    ci_finding: bool
    decides: bool


def inspect_ci(
    inputs: CiInspectionInputs,
    context: FlowContext,
    *,
    initial_status: dict[str, Any] | None = None,
    reset_ci_wait: bool = False,
) -> CiInspection:
    if inputs.reviewer_objected:
        ci = _fast_probe(inputs)
    elif not inputs.is_dirty and not inputs.missing_ref and not inputs.effective_dry_run and not inputs.infra_failed:
        ci = _post_review_gate(inputs, context, initial_status=initial_status, reset_ci_wait=reset_ci_wait)
    else:
        ci = _fallback_probe(inputs, context)
    _count_settled_pipeline(context, inputs.review_target, ci.ci_status)
    return ci


def _count_settled_pipeline(context: FlowContext, review_target: str, ci_status: dict[str, Any]) -> None:
    if ci_status.get("source") != "github_cli" or not ci_status.get("total") or ci_status.get("pending", 0):
        return
    links = (check.get("link") for check in ci_status.get("checks") or [] if isinstance(check, dict))
    run_ids = sorted({run_id for run_id in map(parse_run_id, links) if run_id})
    runs = ",".join(run_ids) or "no-run-id"
    count_accounting(context, "pipeline_runs", event=f"run:{current_decision(context).head or review_target}:{runs}")


def _kept_wait(ci_wait: CiWaitResult | None, ci_status: dict[str, Any]) -> CiWaitResult | None:
    return ci_wait if ci_status.get("pending", 0) else None


def _unmeasured_targeted_without_ci(
    ci_status: dict[str, Any], tests_failed: bool, *, dry_run: bool, unmeasured_blocks: bool
) -> bool:
    if tests_failed or ci_status.get("source") != "github_cli" or ci_status.get("total", 0) != 0:
        return False
    if ci_status.get("test_mode") != "targeted":
        return False
    if dry_run:
        ci_status["measured"] = False
        return False
    if unmeasured_blocks:
        ci_status["measured"] = False
        ci_status["all_passed"] = False
        return True
    return False


def _probe_test_evidence(
    inputs: CiInspectionInputs,
    ci_status: dict[str, Any],
    *,
    blocked: bool,
    unmeasured_blocks: bool,
    exempt: bool = False,
) -> tuple[bool, bool, bool]:
    # why: the --skip-post container host owns test evidence and CI settlement after the container returns.
    if inputs.defer_ci_settle:
        return False, False, False
    # why: a unit job that registers after the wait, while other checks settle, ends the exemption
    head_gate = _HeadTestGate(inputs.test_gate, ci_ran_no_unit_job=exempt and not _lists_unit_check(ci_status))
    dry_run = inputs.effective_dry_run
    tests_failed, not_measured = _apply_guarded_test_evidence(head_gate, ci_status, dry_run, blocked, unmeasured_blocks)
    if not not_measured:
        not_measured = _unmeasured_targeted_without_ci(
            ci_status, tests_failed, dry_run=dry_run, unmeasured_blocks=unmeasured_blocks
        )
    return tests_failed, not_measured, head_gate.read_no_rate


def _apply_unit_step_gate(
    inputs: CiInspectionInputs, ci_status: dict[str, Any], head_sha: str | None, *, require_unit_job: bool
) -> bool:
    if inputs.defer_ci_settle or inputs.effective_dry_run:
        return False
    if ci_status.get("source") == "local_tests":
        # why: no pull request check was read, so no unit job ran and no local run, of Stage 3 or of a resolver,
        # why: stands in for it.
        if not require_unit_job or ci_status.get("failed", 0) > 0:
            return False
        _mark_local_tests_unmeasured(ci_status)
        return True
    step_ok, _reason = _verify_unit_test_step(
        ci_status, inputs.repo_dir, head_sha, inputs.github, require_unit_job=require_unit_job
    )
    return not step_ok


def _fast_probe(inputs: CiInspectionInputs) -> CiInspection:
    ci_status = inputs.probe_ci()
    tests_failed, _, _ = _probe_test_evidence(
        inputs,
        ci_status,
        blocked=inputs.infra_failed or inputs.missing_ref,
        unmeasured_blocks=False,
    )
    ci_failed = ci_status.get("failed", 0) > 0 or tests_failed
    return CiInspection(
        ci_status,
        _kept_wait(inputs.ci_wait, ci_status),
        tests_failed,
        False,
        False if ci_failed else None,
        ci_failed,
        True,
    )


def _require_unit_job(ci_status: dict[str, Any], context: FlowContext, local_unmeasured: bool, exempt: bool) -> bool:
    # why: a full-suite flow whose pull request lists no check at all gets a CI finding, not an unmeasured head
    unmeasured_beside_checks = local_unmeasured and ci_status.get("total", 0) > 0
    return unmeasured_beside_checks or _unit_job_required_after_wait(_unit_job_rule(context), ci_status, exempt)


def _unit_job_wait(inputs: CiInspectionInputs) -> _UnitJobWait:
    return _UnitJobWait(
        probe=inputs.probe_ci,
        clock=inputs.clock,
        sleep=inputs.sleep,
        timeout_seconds=resolve_ci_registration_timeout(inputs.ci_registration_timeout),
        poll_seconds=inputs.ci_poll_interval,
    )


def _after_child_unit_job_wait(
    inputs: CiInspectionInputs, context: FlowContext, ci_status: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    rule = _unit_job_rule(context)
    if not _child_head_lacks_unit_job(rule, ci_status):
        return ci_status, False
    with _excluded_iteration_ci_wait(inputs.iteration_timer, inputs.clock):
        return _await_child_unit_job(rule, ci_status, _unit_job_wait(inputs))


def _after_unit_rollup_wait(
    inputs: CiInspectionInputs, context: FlowContext, ci_status: dict[str, Any]
) -> dict[str, Any]:
    rule = _unit_job_rule(context)
    if not _unit_rollup_unregistered(rule, ci_status):
        return ci_status
    with _excluded_iteration_ci_wait(inputs.iteration_timer, inputs.clock):
        return _await_unit_rollup(rule, ci_status, _unit_job_wait(inputs))


def _post_review_gate(
    inputs: CiInspectionInputs,
    context: FlowContext,
    *,
    initial_status: dict[str, Any] | None = None,
    reset_ci_wait: bool = False,
) -> CiInspection:
    ci_status, waited, exempt = _settled_ci_status(
        inputs, context, initial_status=initial_status, reset_ci_wait=reset_ci_wait
    )
    prior_wait = None if reset_ci_wait else inputs.ci_wait
    ci_wait = waited if waited and waited.exhausted else _kept_wait(prior_wait, ci_status)
    tests_failed, unmeasured, local_unmeasured = _probe_test_evidence(
        inputs, ci_status, blocked=False, unmeasured_blocks=True, exempt=exempt
    )
    head_sha = current_decision(context).head
    require_unit_job = _require_unit_job(ci_status, context, local_unmeasured, exempt)
    if _apply_unit_step_gate(inputs, ci_status, head_sha, require_unit_job=require_unit_job):
        unmeasured = True
    ci_green, ci_finding = gate_ci_flags(ci_status, tests_failed)
    return CiInspection(ci_status, ci_wait, tests_failed, unmeasured, ci_green, ci_finding, True)


def _settled_ci_status(
    inputs: CiInspectionInputs,
    context: FlowContext,
    *,
    initial_status: dict[str, Any] | None = None,
    reset_ci_wait: bool = False,
) -> tuple[dict[str, Any], CiWaitResult | None, bool]:
    if inputs.defer_ci_settle:
        # why: the host settles CI once after the --skip-post container returns, so the container must not wait too
        return (initial_status if initial_status is not None else inputs.probe_ci()), None, False
    if initial_status is None:
        _await_ci_registration(inputs, context)
        ci_status = inputs.probe_ci()
    else:
        ci_status = initial_status
    ci_status, exempt = _after_child_unit_job_wait(inputs, context, ci_status)
    spent = False if reset_ci_wait else bool(inputs.ci_wait)
    settled, waited = _settle_and_credit(inputs, context, ci_status, spent)
    with_rollup = _after_unit_rollup_wait(inputs, context, settled)
    if with_rollup is settled:
        return settled, waited, exempt
    settled, rollup_waited = _settle_and_credit(inputs, context, with_rollup, spent)
    return settled, rollup_waited or waited, exempt


def _settle_and_credit(
    inputs: CiInspectionInputs, context: FlowContext, ci_status: dict[str, Any], spent: bool
) -> tuple[dict[str, Any], CiWaitResult | None]:
    ci_status, waited = settle_pending_ci(context, inputs.probe_ci, ci_status, inputs.ci_policy, spent)
    if waited is not None:
        _record_ci_wait_timing(context, waited)
    if inputs.iteration_timer is not None:
        # why: the CI wait has its own budget, so it is not charged to the iteration
        inputs.iteration_timer.credit(waited.waited_seconds if waited else 0.0)
    return ci_status, waited


def _prior_ci_wait_seconds(context: FlowContext) -> float:
    prior = context.step_timings.get("review_ci_wait")
    if not isinstance(prior, dict):
        return 0.0
    value = prior.get("wall_seconds")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0


def _record_ci_wait_timing(context: FlowContext, waited: CiWaitResult) -> None:
    total_seconds = _prior_ci_wait_seconds(context) + float(waited.waited_seconds)
    # why: existing inspection tests stub waited with a SimpleNamespace lacking pending_checks
    pending_checks = list(getattr(waited, "pending_checks", ()) or ())
    record_step_timing(
        context,
        "review_ci_wait",
        total_seconds,
        stage="review",
        metadata={"exhausted": waited.exhausted, "pending_checks": pending_checks},
        overhead_seconds=float(waited.waited_seconds),
    )


def _await_ci_registration(inputs: CiInspectionInputs, context: FlowContext) -> None:
    # why: no Stage 3 run, targeted or full, stands in for the unit job, so a head that needs it waits for its checks.
    needs_registration = inputs.test_gate.needs_ci_registration() or _unit_job_rule(context).required
    if not (inputs.pr_allowed and needs_registration and inputs.github.available):
        return
    timer = inputs.iteration_timer
    timeout = resolve_ci_registration_timeout(inputs.ci_registration_timeout)
    inputs.wait_registration(
        context,
        inputs.repo_dir,
        inputs.review_target,
        inputs.proxy_env,
        timer.remaining_capped(timeout) if timer is not None else timeout,
        inputs.ci_poll_interval,
        clock=inputs.clock,
        sleep=inputs.sleep,
        probe=inputs.probe_ci,
    )


def _fallback_probe(inputs: CiInspectionInputs, context: FlowContext) -> CiInspection:
    ci_status, exempt = inputs.probe_ci(), False
    blocked = inputs.infra_failed or inputs.missing_ref
    if not (blocked or inputs.effective_dry_run or inputs.defer_ci_settle):
        ci_status, exempt = _after_child_unit_job_wait(inputs, context, ci_status)
        ci_status = _after_unit_rollup_wait(inputs, context, ci_status)
    tests_failed, unmeasured, local_unmeasured = _probe_test_evidence(
        inputs,
        ci_status,
        blocked=blocked,
        unmeasured_blocks=True,
        exempt=exempt,
    )
    require_unit_job = _require_unit_job(ci_status, context, local_unmeasured, exempt)
    if not blocked and _apply_unit_step_gate(inputs, ci_status, None, require_unit_job=require_unit_job):
        unmeasured = True
    ci_finding = not ci_status.get("all_passed", False) or tests_failed
    return CiInspection(
        ci_status,
        _kept_wait(inputs.ci_wait, ci_status),
        tests_failed,
        unmeasured,
        _ci_green(ci_status, tests_failed),
        ci_finding,
        not inputs.effective_dry_run,
    )
