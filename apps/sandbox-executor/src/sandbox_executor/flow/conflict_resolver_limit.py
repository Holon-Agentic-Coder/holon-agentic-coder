from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sandbox_executor.flow.conflict_resolver_tiers import next_tier
from sandbox_executor.flow.limit_wait import (
    BEYOND_WINDOW,
    REPEATED_RESET,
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


@dataclass(frozen=True)
class LimitAction:
    next_tier: str | None
    wait_seconds: float | None = None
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
    log: Callable[..., None]


def verdict_quota_stop(verdict: Mapping[str, Any]) -> QuotaStop | None:
    if verdict.get("verdict") != "agent_failed":
        return None
    return read_quota_stop(verdict.get("reason"))


def handle_conflict_limit(state: ConflictLimitState, tier: str, stop: QuotaStop) -> LimitAction:
    if stop.account_wide:
        return _handle_account_limit(state, tier, stop)
    return _handle_model_limit(state, tier, stop)


def _handle_account_limit(state: ConflictLimitState, tier: str, stop: QuotaStop) -> LimitAction:
    now = state.clock.now()
    record = build_record(
        "conflict_resolver",
        ExhaustedRunner(state.agent, tier),
        stop,
        now.strftime(RECORD_TIME_FORMAT),
    )
    max_wait = active_flow_limits().limit_wait_max_seconds
    decision = decide_limit_wait(record, now, max_wait)
    resume_after = record.get("resume_after")
    if decision.kind == WAITING and str(resume_after) not in state.waited_resets:
        state.waited_resets.add(str(resume_after))
        state.log(
            f"Account limit: {state.agent} / {tier} is stopped by a limit that covers the whole account; "
            f"waiting {decision.seconds:.0f}s until {resume_after} "
            f"({LIMIT_WAIT_MAX_SECONDS_ENV}={max_wait}) without trying other models."
        )
        state.clock.sleep(decision.seconds)
        state.log(f"Account limit reset passed; retrying conflict resolver on {state.agent} / {tier}.")
        return LimitAction(next_tier=tier, wait_seconds=decision.seconds)
    effective_kind = REPEATED_RESET if decision.kind == WAITING else decision.kind
    detail = _account_halt_detail(state.agent, tier, effective_kind, decision, max_wait)
    state.log(detail)
    return LimitAction(next_tier=None, detail=detail)


def _account_halt_detail(agent: str, tier: str, kind: str, decision: LimitWaitDecision, max_wait: int) -> str:
    resume_after = decision.record.get("resume_after")
    if kind == BEYOND_WINDOW:
        return (
            f"Account limit: {agent} / {tier} is out of quota; reset at {resume_after} lies "
            f"{decision.seconds:.0f}s away, beyond {LIMIT_WAIT_MAX_SECONDS_ENV}={max_wait}; "
            "no other model is tried."
        )
    if kind == REPEATED_RESET:
        return (
            f"Account limit: {agent} / {tier} is still out of quota after waiting until {resume_after}; "
            "halting without trying other models."
        )
    return f"Account limit: {agent} / {tier} is out of quota and named no reset time; no other model is tried."


def _handle_model_limit(state: ConflictLimitState, tier: str, stop: QuotaStop) -> LimitAction:
    exhausted = ExhaustedRunner(state.agent, tier)
    target = _StepDownTarget(state.agent, tier, state.log)
    record = step_down_for_quota(target, exhausted, stop, now=state.clock.now())
    if record is not None:
        replacement = str(record["replacement_model"])
        if replacement not in state.tried_tiers:
            return LimitAction(next_tier=replacement)
    if not active_flow_limits().no_fallback:
        candidate = next_tier(state.ladder, tier)
        if candidate is not None and candidate not in state.tried_tiers:
            state.log(
                f"Quota step-down: {state.agent} / {tier} is out of quota ({_resume_after_text(stop)}); "
                f"continuing on {candidate}."
            )
            return LimitAction(next_tier=candidate)
    return LimitAction(
        next_tier=None,
        detail=f"Model limit: {state.agent} / {tier} is out of quota; no untried model remains.",
    )


def _resume_after_text(stop: QuotaStop) -> str:
    if stop.reset_at is None:
        return "no reset time was named"
    return f"resume after {(stop.reset_at + RESUME_MARGIN).strftime(RECORD_TIME_FORMAT)}"
