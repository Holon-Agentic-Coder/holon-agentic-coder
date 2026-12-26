from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sandbox_executor.flow.limit_wait import (
    BEYOND_WINDOW,
    NO_RESET_TIME,
    WAITING,
    LimitClock,
    LimitWaitDecision,
    decide_limit_wait,
)
from sandbox_executor.flow_limits import LIMIT_WAIT_MAX_SECONDS_ENV, active_flow_limits
from sandbox_executor.quota_park import RECORD_TIME_FORMAT, ExhaustedRunner, QuotaStop, build_record, read_quota_stop
from sandbox_executor.quota_step_down import step_down_for_quota

AGENT_FAILED = "agent_failed"
CONFLICT_RESOLVER_STAGE = "conflict_resolver"
NO_OTHER_MODEL_IS_TRIED = "no other model is tried"


@dataclass(frozen=True)
class NextDispatch:
    tier: str | None
    halt_detail: str = ""


@dataclass
class SyncLimitState:
    agent: str
    ladder: tuple[str, ...]
    log: Callable[[str], None]
    clock: LimitClock = field(default_factory=LimitClock)
    tried_tiers: set[str] = field(default_factory=set)
    waited_resets: set[str] = field(default_factory=set)
    next_tier: str | None = None

    @property
    def first_untried_ladder_tier(self) -> str | None:
        return next((tier for tier in self.ladder if tier not in self.tried_tiers), None)


@dataclass
class _HeldStepDown:
    agent: str
    model: str
    # why: the step-down protocol may pass the message by keyword, which a one-positional-parameter callable rejects.
    log: Callable[..., None]


def dispatch_after_failure(state: SyncLimitState, failed_tier: str, verdict: Mapping[str, Any]) -> NextDispatch:
    stop = read_quota_stop(verdict.get("reason")) if verdict.get("verdict") == AGENT_FAILED else None
    if stop is None:
        return NextDispatch(state.first_untried_ladder_tier)
    if stop.account_wide:
        return _wait_for_account_reset(state, failed_tier, stop)
    return _continue_on_another_model(state, failed_tier, stop)


def _halted(state: SyncLimitState, halt_detail: str) -> NextDispatch:
    state.log(halt_detail)
    return NextDispatch(None, halt_detail)


def _wait_for_account_reset(state: SyncLimitState, tier: str, stop: QuotaStop) -> NextDispatch:
    now = state.clock.now()
    park = build_record(
        CONFLICT_RESOLVER_STAGE, ExhaustedRunner(state.agent, tier), stop, now.strftime(RECORD_TIME_FORMAT)
    )
    max_wait_seconds = active_flow_limits().limit_wait_max_seconds
    wait = decide_limit_wait(park, now, max_wait_seconds)
    resume_after = str(park["resume_after"])
    if wait.kind != WAITING or resume_after in state.waited_resets:
        return _halted(state, _account_halt_detail(wait, max_wait_seconds))
    state.waited_resets.add(resume_after)
    state.log(
        f"Account limit: {state.agent} / {tier} is stopped by a limit that covers the whole account, which resets "
        f"at {park['reset_at']}; waiting {wait.seconds:.0f}s until {resume_after} "
        f"({LIMIT_WAIT_MAX_SECONDS_ENV}={max_wait_seconds}); {NO_OTHER_MODEL_IS_TRIED}."
    )
    state.clock.sleep(wait.seconds)
    state.log(f"Account limit reset passed; the conflict resolver runs again on {state.agent} / {tier}.")
    return NextDispatch(tier)


def _account_halt_detail(wait: LimitWaitDecision, max_wait_seconds: int) -> str:
    park = wait.record
    stopped = (
        f"Account limit: {park['exhausted_agent']} / {park['exhausted_model']} is stopped by a limit that covers "
        "the whole account"
    )
    if wait.kind == NO_RESET_TIME:
        return f"{stopped} and named no reset time; {NO_OTHER_MODEL_IS_TRIED}."
    if wait.kind == BEYOND_WINDOW:
        return (
            f"{stopped}, which resets at {park['reset_at']}; resuming after {park['resume_after']} lies "
            f"{wait.seconds:.0f}s away, beyond {LIMIT_WAIT_MAX_SECONDS_ENV}={max_wait_seconds}; "
            f"{NO_OTHER_MODEL_IS_TRIED}."
        )
    return (
        f"{stopped} and is still stopped after waiting until {park['resume_after']} for the reset at "
        f"{park['reset_at']}; halting instead of waiting again; {NO_OTHER_MODEL_IS_TRIED}."
    )


def _continue_on_another_model(state: SyncLimitState, tier: str, stop: QuotaStop) -> NextDispatch:
    held_lines: list[str] = []
    step_down = step_down_for_quota(
        _HeldStepDown(state.agent, tier, held_lines.append),
        ExhaustedRunner(state.agent, tier),
        stop,
        now=state.clock.now(),
    )
    exhausted = f"Model limit: {state.agent} / {tier} is out of quota ({_named_reset(stop)})"
    if active_flow_limits().no_fallback:
        return _halted(state, f"{exhausted}; quota step-down is disabled by --no-fallback.")
    named_model = str(step_down["replacement_model"]) if step_down is not None else None
    if named_model is not None and named_model not in state.tried_tiers:
        # why: the held line says "continuing on <model>", which is true only when that model is dispatched next.
        for line in held_lines:
            state.log(line)
        return NextDispatch(named_model)
    untried_tier = state.first_untried_ladder_tier
    if untried_tier is None:
        return _halted(state, f"{exhausted}; no untried model is left.")
    state.log(f"{exhausted}; continuing on {untried_tier}.")
    return NextDispatch(untried_tier)


def _named_reset(stop: QuotaStop) -> str:
    if stop.reset_at is None:
        return "no reset time was named"
    return f"resets at {stop.reset_at.strftime(RECORD_TIME_FORMAT)}"
