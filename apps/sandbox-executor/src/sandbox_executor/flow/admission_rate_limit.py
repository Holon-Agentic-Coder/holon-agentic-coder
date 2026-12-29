from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial

from sandbox_executor.flow.admission_decision import AdmissionDecision
from sandbox_executor.flow.admission_lock import AdmissionLockError
from sandbox_executor.flow.admission_state import AdmissionRecord, blocked_record
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.in_flight import passing_over_waiters_refused_by
from sandbox_executor.github_rate_limit_scope import deferred_refusals_of_scope, stopped_while_waiting
from sandbox_executor.ledger.order import utc_now_z

MAX_RATE_LIMIT_WAITS_PER_ADMISSION = 2
RATE_LIMIT_REFUSAL_KIND = "github_rate_limit"
_UNNAMED_REFUSED_READ = "a GitHub read was refused by a rate limit"

AdmissionLockHold = Callable[[], contextlib.AbstractContextManager[str]]
AdmissionDecider = Callable[[FlowContext], AdmissionDecision]
AdmissionRecorder = Callable[[AdmissionDecision], AdmissionDecision]


@dataclass(frozen=True)
class _WaitOutsideTheLock:
    seconds: float
    sleep: Callable[[float], None]
    rate_limit: str
    unanswered_read: str | None


def _rate_limit_refusal(unanswered_read: str | None, why_no_wait_is_made: str) -> AdmissionDecision:
    reason = f"{unanswered_read or _UNNAMED_REFUSED_READ}; no rate-limit wait is made: {why_no_wait_is_made}"
    return AdmissionDecision(False, reason=reason, refusal_kind=RATE_LIMIT_REFUSAL_KIND)


def _ordered_among_waiters_since(context: FlowContext, first_decision_at: str) -> FlowContext:
    previous = AdmissionRecord.from_dict(context.admission)
    if previous is not None and not previous.blocked:
        return context
    # why: a flow refused because of this one during the wait would otherwise count as older, and neither is admitted
    return replace(context, admission=blocked_record(previous, (), first_decision_at).to_dict())


def _decide_after_a_wait(context: FlowContext, decide_in_order: Callable[[], AdmissionDecision]) -> AdmissionDecision:
    # why: a blocked flow is not in flight to others and an admitted flow never defers, so neither passes a waiter over
    if AdmissionRecord.from_dict(context.admission) is not None:
        return decide_in_order()
    # why: a flow it refused keeps its older blocked_since, so deferring to that flow would admit neither
    with passing_over_waiters_refused_by(str(context.plan_branch or "")):
        return decide_in_order()


def _decide_under_one_hold(
    context: FlowContext,
    hold_admission_lock: AdmissionLockHold,
    decide: Callable[[], AdmissionDecision],
    record: AdmissionRecorder,
    waits_left: int,
) -> AdmissionDecision | _WaitOutsideTheLock:
    with hold_admission_lock():
        decision = decide()
        deferred = deferred_refusals_of_scope()
        if deferred is None or not deferred.entries:
            return record(decision)
        shortest = deferred.shortest_wait()
        seconds = shortest.seconds if shortest is not None else None
        if shortest is not None and seconds is not None and waits_left > 0:
            return _WaitOutsideTheLock(seconds, shortest.sleep, shortest.reason, decision.reason)
        # why: the override is recorded under the hold that computed it, or discovery could miss the admission
        if context.allow_overlap:
            return record(decision)
        waits_are_used_up = f"{MAX_RATE_LIMIT_WAITS_PER_ADMISSION} rate-limit waits were already made"
        return _rate_limit_refusal(decision.reason, waits_are_used_up if shortest else deferred.entries[0].reason)


def admit_with_rate_limit_waits_outside_the_lock(
    context: FlowContext,
    hold_admission_lock: AdmissionLockHold,
    decide: AdmissionDecider,
    record: AdmissionRecorder,
) -> AdmissionDecision:
    waits_left = MAX_RATE_LIMIT_WAITS_PER_ADMISSION
    decide_in_order = partial(decide, _ordered_among_waiters_since(context, utc_now_z()))
    decide_now = decide_in_order
    while True:
        try:
            outcome = _decide_under_one_hold(context, hold_admission_lock, decide_now, record, waits_left)
        # why: even under --allow-overlap an admission must be recorded under the lock, or discovery could miss it
        except AdmissionLockError as exc:
            lock_failure = f"the admission lock could not be taken: {exc}"
            return AdmissionDecision(False, reason=lock_failure, refusal_kind=exc.kind)
        if isinstance(outcome, AdmissionDecision):
            return outcome
        wait_number = MAX_RATE_LIMIT_WAITS_PER_ADMISSION - waits_left + 1
        context.log(
            f"Stage 3 admission: {outcome.rate_limit}; the admission lock is released for a wait of "
            f"{outcome.seconds:.0f} s (rate-limit wait {wait_number} of {MAX_RATE_LIMIT_WAITS_PER_ADMISSION})."
        )
        if not stopped_while_waiting(outcome.seconds, outcome.sleep):
            waits_left -= 1
        elif context.allow_overlap:
            waits_left = 0
        else:
            return _rate_limit_refusal(outcome.unanswered_read, "the rate-limit wait was stopped")
        decide_now = partial(_decide_after_a_wait, context, decide_in_order)
