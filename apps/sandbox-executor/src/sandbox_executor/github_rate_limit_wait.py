from __future__ import annotations

import contextlib
import contextvars
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

logger = logging.getLogger(__name__)

PRIMARY_QUOTA_WINDOW_SECONDS = 3600.0
GRAPHQL_RESOURCE = "graphql"
REST_RESOURCE = "core"

_WAIT_MARGIN_SECONDS = 2.0
_MAX_WAITS_PER_CALL = 2
_MAX_COMMAND_LABEL_WORDS = 2
_MAX_EPOCH_DIGITS = 11
_PRIMARY_REFUSAL = re.compile(r"API rate limit (?:already )?exceeded", re.IGNORECASE)
_SECONDARY_REFUSAL = re.compile(r"secondary rate limit", re.IGNORECASE)
_QUOTA_HEADER = re.compile(
    r"^x-ratelimit-(remaining|reset|resource):[ \t]*([A-Za-z0-9_-]{1,32})[ \t]*\r?$", re.IGNORECASE | re.MULTILINE
)
_GRAPHQL_MENTION = re.compile(r"graphql", re.IGNORECASE)
# why: a command word is logged only when it is a known gh word, so an argument value can never reach the log
_LOGGABLE_COMMAND_WORDS = frozenset(
    {
        *("api", "auth", "issue", "pr", "repo", "run", "workflow"),
        *("checks", "comment", "create", "diff", "download", "edit", "graphql", "list", "merge", "rerun", "review"),
        *("status", "token", "view"),
    }
)
# why: both calls print the response headers and cost one request; the rate_limit endpoint is never called
_HEADER_PRINTING_CALLS: Mapping[str, tuple[str, ...]] = {
    GRAPHQL_RESOURCE: ("gh", "api", "--include", "graphql", "-f", "query=query{viewer{login}}"),
    REST_RESOURCE: ("gh", "api", "--include", "user"),
}
_OTHER_RESOURCE = {GRAPHQL_RESOURCE: REST_RESOURCE, REST_RESOURCE: GRAPHQL_RESOURCE}
_SPAWN_ERRORS = (OSError, subprocess.SubprocessError, ValueError)
_NO_RESET_READ = "no reset time could be read from GitHub"
_ISO_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

Runner = Callable[..., Any]


@dataclass(frozen=True)
class GitHubQuota:
    resource: str
    remaining: int
    reset: int

    @property
    def exhausted(self) -> bool:
        return self.remaining <= 0

    def reset_iso_utc(self) -> str:
        reset_instant = datetime.fromtimestamp(self.reset, UTC)
        return reset_instant.strftime(_ISO_UTC_FORMAT)


@dataclass(frozen=True)
class RateLimitClock:
    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep


default_clock = RateLimitClock()

SecondsAWaitMayTake = Callable[[], float]
_ScopeBound = Callable[[], float | None]


class RateLimitCreditedTimer(Protocol):
    def crediting_rate_limit_wait(self) -> contextlib.AbstractContextManager[None]: ...


@dataclass(frozen=True)
class _WaitScope:
    bound: _ScopeBound
    timers: tuple[RateLimitCreditedTimer, ...] = ()
    stop_event: threading.Event | None = None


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
    outer: _WaitScope | None, seconds_a_wait_may_take: SecondsAWaitMayTake, credit_timer: RateLimitCreditedTimer | None
) -> _WaitScope:
    outer_timers = outer.timers if outer is not None else ()
    own_timers = (credit_timer,) if credit_timer is not None else ()
    return _WaitScope(
        bound=_narrowed_bound(outer, seconds_a_wait_may_take),
        timers=(*outer_timers, *own_timers),
        stop_event=outer.stop_event if outer is not None else None,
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
    seconds_a_wait_may_take: SecondsAWaitMayTake, credit_timer: RateLimitCreditedTimer | None = None
) -> Generator[None]:
    scope = _nested_scope(_current_scope(), seconds_a_wait_may_take, credit_timer)
    owner = threading.get_ident()
    token = _INNERMOST_SCOPE.set(scope)
    _push_owner_scope(owner, scope)
    try:
        yield
    finally:
        _pop_owner_scope(owner)
        _INNERMOST_SCOPE.reset(token)


@contextlib.contextmanager
def watcher_wait_scope(stop_event: threading.Event) -> Generator[None]:
    inherited = _INNERMOST_SCOPE.get()
    inherited_bound: _ScopeBound = inherited.bound if inherited is not None else lambda: None
    token = _INNERMOST_SCOPE.set(_WaitScope(bound=inherited_bound, stop_event=stop_event))
    try:
        yield
    finally:
        _INNERMOST_SCOPE.reset(token)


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


def _wait_bound_seconds() -> float:
    scope_bound = scope_wait_bound_seconds()
    return PRIMARY_QUOTA_WINDOW_SECONDS if scope_bound is None else scope_bound


def _stream_text(stream: Any) -> str:
    if isinstance(stream, bytes):
        return stream.decode("utf-8", errors="replace")
    return stream if isinstance(stream, str) else ""


def _output_text(result: Any) -> str:
    return f"{_stream_text(getattr(result, 'stdout', None))}\n{_stream_text(getattr(result, 'stderr', None))}"


def _quota_in(text: str, resource_when_unnamed: str) -> GitHubQuota | None:
    headers = {name.lower(): value for name, value in _QUOTA_HEADER.findall(text)}
    remaining, reset = headers.get("remaining", ""), headers.get("reset", "")
    if not (remaining.isdigit() and reset.isdigit() and len(reset) <= _MAX_EPOCH_DIGITS):
        return None
    return GitHubQuota(headers.get("resource", resource_when_unnamed).lower(), int(remaining), int(reset))


def read_quota(run: Runner, resource: str, **spawn_options: Any) -> GitHubQuota | None:
    header_printing_call = _HEADER_PRINTING_CALLS.get(resource)
    if header_printing_call is None:
        return None
    captured = {**spawn_options, "capture_output": True, "text": True, "check": False}
    try:
        answer = run(list(header_printing_call), **captured)
    except _SPAWN_ERRORS as exc:
        logger.debug("GitHub %s quota read failed (%s)", resource, type(exc).__name__)
        return None
    return _quota_in(_output_text(answer), resource)


def _is_gh_command(argv: Any) -> bool:
    leading_word = argv[:1] if isinstance(argv, list | tuple) else ()
    return list(leading_word) == ["gh"]


def _is_primary_refusal(result: Any) -> bool:
    if getattr(result, "returncode", 0) == 0:
        return False
    text = _output_text(result)
    return _SECONDARY_REFUSAL.search(text) is None and _PRIMARY_REFUSAL.search(text) is not None


def _command_label(argv: Sequence[Any]) -> str:
    words = ["gh"]
    for word in argv[1 : 1 + _MAX_COMMAND_LABEL_WORDS]:
        if not isinstance(word, str) or word not in _LOGGABLE_COMMAND_WORDS:
            break
        words.append(word)
    return " ".join(words)


def _refusing_resource(argv: Sequence[Any], refusal_text: str) -> str:
    named_in_arguments = any(isinstance(word, str) and word.lower() == GRAPHQL_RESOURCE for word in argv)
    if named_in_arguments or _GRAPHQL_MENTION.search(refusal_text):
        return GRAPHQL_RESOURCE
    return REST_RESOURCE


@dataclass(frozen=True)
class _QuotaReading:
    exhausted: GitHubQuota | None
    every_resource_read: bool


def _quota_reading(run: Runner, argv: Sequence[Any], spawn_options: Mapping[str, Any], refusal: Any) -> _QuotaReading:
    refusal_text = _output_text(refusal)
    guessed = _refusing_resource(argv, refusal_text)
    named_by_refusal = _quota_in(refusal_text, guessed)
    if named_by_refusal is not None and named_by_refusal.exhausted:
        return _QuotaReading(named_by_refusal, every_resource_read=True)
    for resource in (guessed, _OTHER_RESOURCE[guessed]):
        quota = read_quota(run, resource, **spawn_options)
        if quota is None:
            return _QuotaReading(None, every_resource_read=False)
        if quota.exhausted:
            return _QuotaReading(quota, every_resource_read=True)
    return _QuotaReading(None, every_resource_read=True)


@dataclass(frozen=True)
class _WaitDecision:
    seconds: float = 0.0
    quota: GitHubQuota | None = None
    refusal_stands_because: str = ""


def _decide_wait(reading: _QuotaReading, now: float, bound_seconds: float) -> _WaitDecision:
    quota = reading.exhausted
    if quota is None:
        return _WaitDecision(refusal_stands_because="" if reading.every_resource_read else _NO_RESET_READ)
    seconds = max(0.0, quota.reset - now) + _WAIT_MARGIN_SECONDS
    if seconds > bound_seconds:
        beyond_bound = (
            f"the {quota.resource} quota (remaining={quota.remaining}) resets at {quota.reset_iso_utc()}, "
            f"{seconds:.0f} s away, beyond the wait bound of {bound_seconds:.0f} s"
        )
        return _WaitDecision(refusal_stands_because=beyond_bound)
    return _WaitDecision(seconds=seconds, quota=quota)


def _wait_out(decision: _WaitDecision, command_label: str, sleep: Callable[[float], None]) -> bool:
    quota = decision.quota
    if quota is None:
        logger.warning("GitHub refused '%s' with a rate limit but no quota is exhausted; retrying now", command_label)
        return False
    logger.warning(
        "GitHub %s rate limit reached (remaining=%d, reset=%s); waiting %.0f s before retrying '%s'",
        quota.resource,
        quota.remaining,
        quota.reset_iso_utc(),
        decision.seconds,
        command_label,
    )
    return stopped_while_waiting(decision.seconds, sleep)


# why: a refused gh call changed nothing on GitHub, so repeating the same command after the reset is safe
@dataclass(frozen=True)
class GitHubRateLimitWait:
    run: Runner
    clock: RateLimitClock | None = None

    def __call__(self, argv: Any, **spawn_options: Any) -> Any:
        result = self.run(argv, **spawn_options)
        if not _is_gh_command(argv):
            return result
        clock = self.clock or default_clock
        command_label = _command_label(argv)
        for _ in range(_MAX_WAITS_PER_CALL):
            if not _is_primary_refusal(result):
                return result
            reading = _quota_reading(self.run, argv, spawn_options, result)
            decision = _decide_wait(reading, clock.now(), _wait_bound_seconds())
            if decision.refusal_stands_because:
                logger.warning(
                    "GitHub rate limit refusal of '%s' is returned unchanged: %s",
                    command_label,
                    decision.refusal_stands_because,
                )
                return result
            if _wait_out(decision, command_label, clock.sleep):
                logger.warning(
                    "GitHub rate limit refusal of '%s' is returned unchanged: the wait was stopped", command_label
                )
                return result
            result = self.run(argv, **spawn_options)
        return result
