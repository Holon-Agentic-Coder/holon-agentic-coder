from __future__ import annotations

import contextlib
import contextvars
import threading
from collections.abc import Callable, Generator
from dataclasses import dataclass, field, replace
from typing import Protocol

SecondsAWaitMayTake = Callable[[], float]
_ScopeBound = Callable[[], float | None]


class RateLimitCreditedTimer(Protocol):
    def crediting_rate_limit_wait(self) -> contextlib.AbstractContextManager[None]: ...

    def marking_running_outside_budget_wait(self) -> contextlib.AbstractContextManager[object]: ...


@dataclass(frozen=True)
class DeferredRefusal:
    seconds: float | None
    sleep: Callable[[float], None]
    reason: str


@dataclass
class DeferredRefusals:
    entries: list[DeferredRefusal] = field(default_factory=list)

    def shortest_wait(self) -> DeferredRefusal | None:
        waitable = [entry for entry in self.entries if entry.seconds is not None]
        return min(waitable, key=lambda entry: entry.seconds or 0.0, default=None)


@dataclass(frozen=True)
class _WaitScope:
    bound: _ScopeBound
    timers: tuple[RateLimitCreditedTimer, ...] = ()
    stop_event: threading.Event | None = None
    ci_wait_timer: RateLimitCreditedTimer | None = None
    deferred: DeferredRefusals | None = None


_INNERMOST_SCOPE: contextvars.ContextVar[_WaitScope | None] = contextvars.ContextVar(
    "holon_github_rate_limit_wait_scope", default=None
)
_OWNER_SCOPE_STACKS: dict[int, list[_WaitScope]] = {}
_OWNER_SCOPE_STACKS_LOCK = threading.Lock()


def _current_scope() -> _WaitScope | None:
    scope = _INNERMOST_SCOPE.get()
    if scope is not None:
        return scope
    # why: reviewer and resolver workers do not copy the context; two owners mean two flows, so the quota window applies
    with _OWNER_SCOPE_STACKS_LOCK:
        if len(_OWNER_SCOPE_STACKS) != 1:
            return None
        (only_owner_stack,) = _OWNER_SCOPE_STACKS.values()
        return only_owner_stack[-1]


def _narrowed_bound(outer: _WaitScope | None, seconds_a_wait_may_take: SecondsAWaitMayTake) -> _ScopeBound:
    if outer is None:
        return seconds_a_wait_may_take
    outer_bound = outer.bound

    def narrowest_bound() -> float:
        own_seconds = seconds_a_wait_may_take()
        outer_seconds = outer_bound()
        return own_seconds if outer_seconds is None else min(outer_seconds, own_seconds)

    return narrowest_bound


def _nested_scope(
    outer: _WaitScope | None,
    seconds_a_wait_may_take: SecondsAWaitMayTake,
    credit_timer: RateLimitCreditedTimer | None,
    credits_ci_wait: bool,
) -> _WaitScope:
    outer_timers = outer.timers if outer is not None else ()
    own_timers = (credit_timer,) if credit_timer is not None else ()
    outer_ci_wait_timer = outer.ci_wait_timer if outer is not None else None
    return _WaitScope(
        bound=_narrowed_bound(outer, seconds_a_wait_may_take),
        timers=(*outer_timers, *own_timers),
        stop_event=outer.stop_event if outer is not None else None,
        ci_wait_timer=credit_timer if credits_ci_wait and credit_timer is not None else outer_ci_wait_timer,
        deferred=outer.deferred if outer is not None else None,
    )


def _push_owner_scope(owner: int, scope: _WaitScope) -> None:
    with _OWNER_SCOPE_STACKS_LOCK:
        _OWNER_SCOPE_STACKS.setdefault(owner, []).append(scope)


def _pop_owner_scope(owner: int) -> None:
    with _OWNER_SCOPE_STACKS_LOCK:
        stack = _OWNER_SCOPE_STACKS[owner]
        stack.pop()
        if not stack:
            del _OWNER_SCOPE_STACKS[owner]


@contextlib.contextmanager
def rate_limit_wait_bound(
    seconds_a_wait_may_take: SecondsAWaitMayTake,
    credit_timer: RateLimitCreditedTimer | None = None,
    credits_ci_wait: bool = False,
) -> Generator[None]:
    scope = _nested_scope(_current_scope(), seconds_a_wait_may_take, credit_timer, credits_ci_wait)
    owner = threading.get_ident()
    token = _INNERMOST_SCOPE.set(scope)
    # why: a worker thread that opens its own bound reads the owner stack and must keep its own waiting
    _push_owner_scope(owner, replace(scope, deferred=None))
    try:
        yield
    finally:
        _pop_owner_scope(owner)
        _INNERMOST_SCOPE.reset(token)


@contextlib.contextmanager
def watcher_wait_scope(stop_event: threading.Event) -> Generator[None]:
    inherited = _INNERMOST_SCOPE.get()
    inherited_bound: _ScopeBound = inherited.bound if inherited is not None else lambda: None
    inherited_deferred = inherited.deferred if inherited is not None else None
    token = _INNERMOST_SCOPE.set(_WaitScope(bound=inherited_bound, stop_event=stop_event, deferred=inherited_deferred))
    try:
        yield
    finally:
        _INNERMOST_SCOPE.reset(token)


@contextlib.contextmanager
def deferring_rate_limit_waits() -> Generator[DeferredRefusals]:
    inherited = _current_scope() or _WaitScope(bound=lambda: None)
    deferred = DeferredRefusals()
    # why: worker threads and other flows of the process must keep their own waiting, so no owner stack sees this scope
    token = _INNERMOST_SCOPE.set(replace(inherited, deferred=deferred))
    try:
        yield deferred
    finally:
        _INNERMOST_SCOPE.reset(token)


def deferred_refusals_of_scope() -> DeferredRefusals | None:
    scope = _INNERMOST_SCOPE.get()
    return None if scope is None else scope.deferred


def scope_wait_bound_seconds() -> float | None:
    scope = _current_scope()
    return None if scope is None else scope.bound()


def stopped_while_waiting(seconds: float, sleep: Callable[[float], None]) -> bool:
    scope = _current_scope() or _WaitScope(bound=lambda: None)
    with contextlib.ExitStack() as credited_timers:
        for timer in scope.timers:
            credited_timers.enter_context(timer.crediting_rate_limit_wait())
        if scope.stop_event is not None:
            return scope.stop_event.wait(seconds)
        sleep(seconds)
        return False


@contextlib.contextmanager
def marking_running_ci_wait() -> Generator[None]:
    scope = _current_scope()
    if scope is None or scope.ci_wait_timer is None:
        yield
        return
    # why: only a timer whose callers credit the CI wait is marked; the CI inspection module cannot pass it
    with scope.ci_wait_timer.marking_running_outside_budget_wait():
        yield
