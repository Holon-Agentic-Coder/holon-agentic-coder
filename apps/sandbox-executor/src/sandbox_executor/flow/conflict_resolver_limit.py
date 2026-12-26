from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sandbox_executor.flow.conflict_resolver_tiers import next_tier
from sandbox_executor.flow.limit_wait import (
    BEYOND_WINDOW,
    NO_RESET_TIME,
    WAITING,
    LimitClock,
    LimitWaitDecision,
    decide_limit_wait,
)
from sandbox_executor.flow_limits import LIMIT_WAIT_MAX_SECONDS_ENV, active_flow_limits
from sandbox_executor.quota_park import (
    RECORD_TIME_FORMAT,
    RESUME_MARGIN,
    ExhaustedRunner,
    QuotaStop,
    build_record,
    read_quota_stop,
)
from sandbox_executor.quota_step_down import step_down_for_quota

AGENT_FAILED = "agent_failed"
CONFLICT_RESOLVER_STAGE = "conflict_resolver"


@dataclass(frozen=True)
class LimitAction:
    next_tier: str | None
    detail: str = ""


@dataclass
class ConflictLimitState:
    agent: str
    ladder: tuple[str, ...]
    log: Callable[[str], None]
    clock: LimitClock = field(default_factory=LimitClock)
    tried_tiers: set[str] = field(default_factory=set)
    waited_resets: set[str] = field(default_factory=set)
    next_tier: str | None = None


@dataclass
class _StepDownTarget:
    agent: str
    model: str
    # why: the step-down protocol passes the line by keyword or by position, so the held log accepts both.
    log: Callable[..., None]


def tier_after_failure(state: ConflictLimitState, tier: str, verdict: Mapping[str, Any]) -> LimitAction:
    stop = read_quota_stop(verdict.get("reason")) if verdict.get("verdict") == AGENT_FAILED else None
    if stop is None:
        return LimitAction(_next_untried_tier(state, tier))
    if stop.account_wide:
        return _wait_out_account_limit(state, tier, stop)
    return _step_off_exhausted_model(state, tier, stop)


def _next_untried_tier(state: ConflictLimitState, tier: str) -> str | None:
    candidate = next_tier(state.ladder, tier)
    while candidate is not None and candidate in state.tried_tiers:
        candidate = next_tier(state.ladder, candidate)
    return candidate


def _wait_out_account_limit(state: ConflictLimitState, tier: str, stop: QuotaStop) -> LimitAction:
    now = state.clock.now()
    park = build_record(
        CONFLICT_RESOLVER_STAGE, ExhaustedRunner(state.agent, tier), stop, now.strftime(RECORD_TIME_FORMAT)
    )
    max_wait = active_flow_limits().limit_wait_max_seconds
    decision = decide_limit_wait(park, now, max_wait)
    resume_after = str(park.get("resume_after"))
    if decision.kind != WAITING or resume_after in state.waited_resets:
        halt_detail = _account_halt_detail(f"{state.agent} / {tier}", decision, max_wait)
        state.log(halt_detail)
        return LimitAction(None, halt_detail)
    state.waited_resets.add(resume_after)
    state.log(
        f"Account limit: {state.agent} / {tier} is stopped by a limit that covers the whole account; waiting "
        f"{decision.seconds:.0f}s until {resume_after} ({LIMIT_WAIT_MAX_SECONDS_ENV}={max_wait}); "
        "no other model is tried."
    )
    state.clock.sleep(decision.seconds)
    state.log(f"Account limit reset passed; retrying the conflict resolver on {state.agent} / {tier}.")
    return LimitAction(tier)


def _account_halt_detail(runner: str, decision: LimitWaitDecision, max_wait: int) -> str:
    resume_after = decision.record.get("resume_after")
    if decision.kind == NO_RESET_TIME:
        return f"Account limit: {runner} is out of quota and named no reset time; no other model is tried."
    if decision.kind == BEYOND_WINDOW:
        return (
            f"Account limit: {runner} is out of quota; the reset at {resume_after} lies {decision.seconds:.0f}s "
            f"away, beyond {LIMIT_WAIT_MAX_SECONDS_ENV}={max_wait}; no other model is tried."
        )
    return (
        f"Account limit: {runner} is still out of quota after waiting until {resume_after}; "
        "halting instead of waiting again, and no other model is tried."
    )


def _step_off_exhausted_model(state: ConflictLimitState, tier: str, stop: QuotaStop) -> LimitAction:
    held_lines: list[str] = []
    target = _StepDownTarget(state.agent, tier, held_lines.append)
    step_down = step_down_for_quota(target, ExhaustedRunner(state.agent, tier), stop, now=state.clock.now())
    lower_rung = str(step_down["replacement_model"]) if step_down is not None else None
    if lower_rung not in state.tried_tiers:
        # why: the step-down line names its replacement, which is only true when that model is dispatched next.
        for line in held_lines:
            state.log(line)
        if lower_rung is not None:
            return LimitAction(lower_rung)
    return _continue_up_the_ladder(state, tier, stop)


def _continue_up_the_ladder(state: ConflictLimitState, tier: str, stop: QuotaStop) -> LimitAction:
    no_fallback = active_flow_limits().no_fallback
    higher_rung = None if no_fallback else _next_untried_tier(state, tier)
    if higher_rung is None:
        why_halted = "step-down is disabled by --no-fallback" if no_fallback else "no untried model remains"
        halt_detail = f"Model limit: {state.agent} / {tier} is out of quota; {why_halted}."
        state.log(halt_detail)
        return LimitAction(None, halt_detail)
    state.log(
        f"Quota step-down: {state.agent} / {tier} is out of quota ({_resume_text(stop)}); continuing on {higher_rung}."
    )
    return LimitAction(higher_rung)


def _resume_text(stop: QuotaStop) -> str:
    if stop.reset_at is None:
        return "no reset time was named"
    return f"resume after {(stop.reset_at + RESUME_MARGIN).strftime(RECORD_TIME_FORMAT)}"
