from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from sandbox_executor.flow.constants import CI_REGISTRATION_POLL_SECONDS
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_wait_timing import _slowest_suffix, _TimingLookup
from sandbox_executor.github_rate_limit_scope import marking_running_ci_wait

CI_WAIT_POLL_CEILING_SECONDS = 15.0
_PENDING_BUCKET = "pending"
# why: a transition listener must never abort the wait, so the callback errors are the narrow set the probe can raise
_TRANSITION_ERRORS = (OSError, LookupError, ValueError, TypeError, AttributeError, RuntimeError)
_PENDING_CHECK_STATES = ("IN_PROGRESS", "QUEUED", "PENDING")
_QUEUED_STATE = "QUEUED"


@dataclass(frozen=True)
class CiWaitPolicy:
    budget_seconds: float
    poll_interval: float = CI_REGISTRATION_POLL_SECONDS
    ceiling: float = CI_WAIT_POLL_CEILING_SECONDS
    clock: Callable[[], float] = field(default=time.monotonic)
    sleep: Callable[[float], None] = field(default=time.sleep)
    check_timing: _TimingLookup | None = None
    queued_allowance_seconds: float = 0.0
    on_transition: Callable[[list[dict[str, Any]]], None] | None = None
    event_waiter: Callable[[float], bool] | None = None
    stop_when: Callable[[], bool] | None = None


@dataclass(frozen=True)
class CiWaitResult:
    exhausted: bool
    waited_seconds: float
    budget_seconds: float
    pending_checks: tuple[str, ...]

    def as_record(self) -> dict[str, Any]:
        return {
            "state": "pending" if self.exhausted else "settled",
            "budget_seconds": self.budget_seconds,
            "waited_seconds": round(self.waited_seconds, 3),
            "pending_checks": list(self.pending_checks),
        }


def _is_pending(check: dict[str, Any]) -> bool:
    return (
        str(check.get("bucket") or "").lower() == _PENDING_BUCKET
        or str(check.get("state") or "").upper() in _PENDING_CHECK_STATES
    )


def _named_checks(ci_status: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    checks = [c for c in ci_status.get("checks") or [] if isinstance(c, dict)]
    return [(name, c) for c in checks if (name := str(c.get("name") or "").strip())]


def pending_checks_by_name(ci_status: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {name: check for name, check in _named_checks(ci_status) if _is_pending(check)}


def _check_conclusions(ci_status: dict[str, Any]) -> dict[str, str]:
    return {
        name: str(check.get("bucket") or "").lower() or str(check.get("state") or "").upper() or "unknown"
        for name, check in _named_checks(ci_status)
    }


def _finished_checks(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    still_pending = pending_checks_by_name(after)
    first_entry_by_name = dict(reversed(_named_checks(after)))
    return [
        first_entry_by_name.get(name, {"name": name})
        for name in pending_checks_by_name(before)
        if name not in still_pending
    ]


def _notify_transitions(
    callback: Callable[[list[dict[str, Any]]], None] | None, finished: list[dict[str, Any]]
) -> None:
    if callback is None or not finished:
        return
    # why: a broken streaming listener must not abort the wait; the settled diff still drives the result
    with contextlib.suppress(*_TRANSITION_ERRORS):
        callback(finished)


def _only_queued(ci_status: dict[str, Any]) -> bool:
    pending = [check for _, check in _named_checks(ci_status) if _is_pending(check)]
    return bool(pending) and all(str(check.get("state") or "").upper() == _QUEUED_STATE for check in pending)


def _credit_queued(credit: float, slept: float, ci_status: dict[str, Any], allowance: float) -> float:
    if not _only_queued(ci_status):
        return credit
    return min(max(0.0, allowance), credit + slept)


def is_pending_only(ci_status: dict[str, Any]) -> bool:
    return ci_status.get("pending", 0) > 0 and ci_status.get("failed", 0) == 0


def _initial_poll_interval(policy: CiWaitPolicy) -> float:
    interval = policy.poll_interval if policy.poll_interval > 0 else CI_REGISTRATION_POLL_SECONDS
    return min(interval, policy.ceiling) if policy.ceiling > 0 else interval


def _should_continue_waiting(ci_status: dict[str, Any], stop_on_failure: bool) -> bool:
    return ci_status.get("pending", 0) > 0 and not (stop_on_failure and ci_status.get("failed", 0) > 0)


def _wait_for_next_probe(policy: CiWaitPolicy, interval: float, remaining: float) -> float:
    slept = min(interval, remaining)
    if policy.event_waiter is None:
        policy.sleep(slept)
        return slept
    before = policy.clock()
    try:
        policy.event_waiter(remaining)
    except (OSError, RuntimeError):
        policy.sleep(slept)
        return slept
    return max(0.0, policy.clock() - before)


def _log_transitions(context: FlowContext, before: dict[str, Any], after: dict[str, Any]) -> None:
    pending_before, pending_after = pending_checks_by_name(before), pending_checks_by_name(after)
    remaining = int(after.get("pending", 0) or 0)
    finished = [name for name in pending_before if name not in pending_after]
    conclusions = _check_conclusions(after)
    for name in finished:
        conclusion = conclusions.get(name, "unknown")
        context.log(f"[Review Loop] CI check '{name}' finished: {conclusion} ({remaining} pending).")
    previous = int(before.get("pending", 0) or 0)
    if not finished and remaining != previous:
        context.log(f"[Review Loop] CI checks pending: {previous} -> {remaining}.")


def _log_summary(context: FlowContext, ci_status: dict[str, Any], result: CiWaitResult, suffix: str) -> None:
    if result.exhausted:
        pending = int(ci_status.get("pending", 0) or 0)
        names = ", ".join(result.pending_checks) or "unnamed"
        context.log(
            f"[Review Loop] CI wait budget of {result.budget_seconds:g}s spent: "
            f"{pending} check(s) still pending ({names})."
        )
        return
    passed, failed = int(ci_status.get("passed", 0) or 0), int(ci_status.get("failed", 0) or 0)
    pending = int(ci_status.get("pending", 0) or 0)
    other = max(0, int(ci_status.get("total", 0) or 0) - passed - failed - pending)
    stopped_early_on_failure = pending > 0
    ending, still = (
        ("stopped on a failure", f", {pending} still pending") if stopped_early_on_failure else ("settled", "")
    )
    context.log(
        f"[Review Loop] CI wait {ending} after {result.waited_seconds:g}s: "
        f"{passed} passed, {failed} failed{still}, {other} other{suffix}."
    )


def _log_queued_credit(context: FlowContext, credit: float, policy: CiWaitPolicy) -> None:
    if credit > 0:
        context.log(
            f"[Review Loop] CI wait credited {credit:g}s while every pending check sat queued for a runner "
            f"(allowance {policy.queued_allowance_seconds:g}s)."
        )


def wait_for_pending_ci(
    context: FlowContext,
    probe: Callable[[], dict[str, Any]],
    ci_status: dict[str, Any],
    policy: CiWaitPolicy,
    stop_on_failure: bool = True,
) -> tuple[dict[str, Any], CiWaitResult]:
    start = policy.clock()
    deadline = start + max(0.0, policy.budget_seconds)
    interval = _initial_poll_interval(policy)
    exhausted = stopped = False
    finished: list[dict[str, Any]] = []
    queued_credit = 0.0
    tracking = ci_status.get("pending", 0) > 0
    if tracking:
        context.log(
            f"[Review Loop] Tracking {int(ci_status.get('total', 0) or 0)} GitHub CI check(s): "
            f"{ci_status['pending']} pending (budget {policy.budget_seconds:g}s)."
        )
    while _should_continue_waiting(ci_status, stop_on_failure):
        remaining = deadline + queued_credit - policy.clock()
        if remaining <= 0:
            exhausted = True
            break
        waited_step = _wait_for_next_probe(policy, interval, remaining)
        queued_credit = _credit_queued(queued_credit, waited_step, ci_status, policy.queued_allowance_seconds)
        interval = min(interval * 2, policy.ceiling)
        if policy.stop_when is not None and policy.stop_when():
            stopped = True
            break
        previous, ci_status = ci_status, probe()
        _log_transitions(context, previous, ci_status)
        transitions = _finished_checks(previous, ci_status)
        finished = transitions or finished
        _notify_transitions(policy.on_transition, transitions)
    waited = max(0.0, policy.clock() - start)
    result = CiWaitResult(exhausted, waited, policy.budget_seconds, tuple(pending_checks_by_name(ci_status)))
    if tracking and not stopped:
        suffix = "" if exhausted else _slowest_suffix(finished, policy.check_timing)
        _log_queued_credit(context, queued_credit, policy)
        _log_summary(context, ci_status, result, suffix)
    return ci_status, result


def settle_pending_ci(
    context: FlowContext,
    probe: Callable[[], dict[str, Any]],
    ci_status: dict[str, Any],
    policy: CiWaitPolicy,
    spent: bool,
) -> tuple[dict[str, Any], CiWaitResult | None]:
    if spent or ci_status.get("source") != "github_cli" or ci_status.get("pending", 0) <= 0:
        return ci_status, None
    # why: only the review gate grants it; the fixed-run settle derives its policy from the review policy
    review_policy = replace(policy, queued_allowance_seconds=policy.budget_seconds)
    with marking_running_ci_wait():
        return wait_for_pending_ci(context, probe, ci_status, review_policy)
