from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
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
from sandbox_executor.github_rate_limit_scope import stopped_while_waiting
from sandbox_executor.model_tiers import next_fallback_model
from sandbox_executor.preflight_cooldown import model_marker_path, read_active_marker
from sandbox_executor.quota_park import (
    RECORD_TIME_FORMAT,
    ExhaustedRunner,
    QuotaStop,
    build_record,
    read_quota_stop,
    resume_wording,
)
from sandbox_executor.quota_step_down import step_down_for_quota

_AGENT_FAILED = "agent_failed"
_CONFLICT_RESOLVER_STAGE = "conflict_resolver"
_NO_OTHER_MODEL_IS_TRIED = "no other model is tried"
_NO_MODEL_IS_LEFT = (
    "the conflict resolver has no model left to continue on: each one it may use was tried or is cooling down"
)
# why: a relative reset ("try again in 30s") names a new time after every wait, so only a count ends the waiting.
_MAX_ACCOUNT_WAITS_PER_SYNC = 3


@dataclass(frozen=True)
class _NextDispatch:
    tier: str | None
    halt_detail: str = ""


@dataclass
class _SyncLimitState:
    agent: str
    ladder: tuple[str, ...]
    log: Callable[[str], None]
    clock: LimitClock = field(default_factory=LimitClock)
    tried_tiers: set[str] = field(default_factory=set)
    waited_resets: list[str] = field(default_factory=list)
    next_tier: str | None = None

    @property
    def first_untried_ladder_tier(self) -> str | None:
        return next((tier for tier in self.ladder if tier not in self.tried_tiers), None)

    @property
    def may_wait_again(self) -> bool:
        return len(self.waited_resets) < _MAX_ACCOUNT_WAITS_PER_SYNC


@dataclass
class _HeldStepDown:
    agent: str
    model: str
    # why: the step-down protocol may pass the message by keyword, which a one-positional-parameter callable rejects.
    log: Callable[..., None]


def _dispatch_after_failure(state: _SyncLimitState, failed_tier: str, verdict: Mapping[str, Any]) -> _NextDispatch:
    stop = read_quota_stop(verdict.get("reason")) if verdict.get("verdict") == _AGENT_FAILED else None
    if stop is None:
        return _NextDispatch(state.first_untried_ladder_tier)
    if stop.account_wide:
        return _wait_for_account_reset(state, failed_tier, stop)
    return _continue_on_another_model(state, failed_tier, stop)


def _halted(state: _SyncLimitState, halt_detail: str) -> _NextDispatch:
    state.log(halt_detail)
    return _NextDispatch(None, halt_detail)


def _wait_for_account_reset(state: _SyncLimitState, tier: str, stop: QuotaStop) -> _NextDispatch:
    now = state.clock.now()
    park = build_record(
        _CONFLICT_RESOLVER_STAGE, ExhaustedRunner(state.agent, tier), stop, now.strftime(RECORD_TIME_FORMAT)
    )
    max_wait_seconds = active_flow_limits().limit_wait_max_seconds
    wait = decide_limit_wait(park, now, max_wait_seconds)
    resume_after = str(park["resume_after"])
    if wait.kind != WAITING or resume_after in state.waited_resets or not state.may_wait_again:
        return _halted(state, _account_halt_detail(wait, max_wait_seconds, state.waited_resets))
    state.waited_resets.append(resume_after)
    state.log(
        f"Account limit: {state.agent} / {tier} is stopped by a limit that covers the whole account, which resets "
        f"at {park['reset_at']}; waiting {wait.seconds:.0f}s until {resume_after} "
        f"({LIMIT_WAIT_MAX_SECONDS_ENV}={max_wait_seconds}); {_NO_OTHER_MODEL_IS_TRIED}."
    )
    # why: the wait runs inside a stage, so uncredited seconds would fail a stage that did its work within its budget.
    stopped_while_waiting(wait.seconds, state.clock.sleep)
    state.log(f"Account limit reset passed; the conflict resolver runs again on {state.agent} / {tier}.")
    return _NextDispatch(tier)


def _account_halt_detail(wait: LimitWaitDecision, max_wait_seconds: int, waited_resets: list[str]) -> str:
    park = wait.record
    stopped = (
        f"Account limit: {park['exhausted_agent']} / {park['exhausted_model']} is stopped by a limit that covers "
        "the whole account"
    )
    unknown_zone = park.get("unknown_zone")
    if wait.kind == NO_RESET_TIME and unknown_zone:
        return f"{stopped} and named an {resume_wording(None, unknown_zone)}; {_NO_OTHER_MODEL_IS_TRIED}."
    if wait.kind == NO_RESET_TIME:
        return f"{stopped} and named no reset time; {_NO_OTHER_MODEL_IS_TRIED}."
    if wait.kind == BEYOND_WINDOW:
        return (
            f"{stopped}, which resets at {park['reset_at']}; resuming after {park['resume_after']} lies "
            f"{wait.seconds:.0f}s away, beyond {LIMIT_WAIT_MAX_SECONDS_ENV}={max_wait_seconds}; "
            f"{_NO_OTHER_MODEL_IS_TRIED}."
        )
    return (
        f"{stopped} and is still stopped after waiting until {waited_resets[-1]} (wait {len(waited_resets)} of at "
        f"most {_MAX_ACCOUNT_WAITS_PER_SYNC}); the reset is now named at {park['reset_at']}; halting instead of "
        f"waiting again; {_NO_OTHER_MODEL_IS_TRIED}."
    )


def _next_untried_fallback_model(state: _SyncLimitState, tier: str, now: datetime) -> str | None:
    def _is_untried_and_not_cooling_down(model: str) -> bool:
        marker = read_active_marker(model_marker_path(state.agent, model), now=now.timestamp())
        return model not in state.tried_tiers and marker is None

    return next_fallback_model(state.agent, tier, is_available=_is_untried_and_not_cooling_down)


def _continue_on_another_model(state: _SyncLimitState, tier: str, stop: QuotaStop) -> _NextDispatch:
    now = state.clock.now()
    held_lines: list[str] = []
    step_down = step_down_for_quota(
        _HeldStepDown(state.agent, tier, held_lines.append),
        ExhaustedRunner(state.agent, tier),
        stop,
        now=now,
    )
    exhausted = f"Model limit: {state.agent} / {tier} is out of quota ({_named_reset(stop)})"
    if active_flow_limits().no_fallback:
        return _halted(state, f"{exhausted}; quota step-down is disabled by --no-fallback.")
    named_model = str(step_down["replacement_model"]) if step_down is not None else None
    if named_model is not None and named_model not in state.tried_tiers:
        # why: the held line says "continuing on <model>", which is true only when that model is dispatched next.
        for line in held_lines:
            state.log(line)
        return _NextDispatch(named_model)
    untried_model = _next_untried_fallback_model(state, tier, now) or state.first_untried_ladder_tier
    if untried_model is None:
        return _halted(state, f"{exhausted}; {_NO_MODEL_IS_LEFT}.")
    state.log(f"{exhausted}; continuing on {untried_model}.")
    return _NextDispatch(untried_model)


def _named_reset(stop: QuotaStop) -> str:
    if stop.reset_at is None:
        return resume_wording(None, stop.unknown_zone)
    return f"resets at {stop.reset_at.strftime(RECORD_TIME_FORMAT)}"
