import contextlib
import contextvars
import logging
import math
import threading
import time
from collections.abc import Callable, Generator

from sandbox_executor.budget_limits import UNLIMITED, minutes_text

# why: log filters select the hand-down warning by the budgets logger it was always emitted on
logger = logging.getLogger("sandbox_executor.budgets")

_SECONDS_PER_MINUTE = 60.0
_HANDDOWN_MARGIN_DIVISOR = 10.0
_MIN_HANDDOWN_SECONDS = 1
ENV_STAGE_BUDGET_SECONDS = "HOLON_STAGE_BUDGET_SECONDS"
ENV_TURN_STALL_SECONDS = "HOLON_TURN_STALL_SECONDS"


Clock = Callable[[], float]
Sleeper = Callable[[float], None]
_ClockSpan = tuple[float, float]


def _covered_seconds(started: float, ended: float, spans: list[_ClockSpan]) -> float:
    covered = 0.0
    cursor = started
    for span_start, span_end in sorted(spans):
        overlap_start, overlap_end = max(cursor, span_start), min(ended, span_end)
        if overlap_end > overlap_start:
            covered += overlap_end - overlap_start
            cursor = overlap_end
    return covered


class StageTimer:
    def __init__(self, stage: str, budget_seconds: float | None, clock: Clock = time.monotonic) -> None:
        self.stage = stage
        self.budget_seconds = None if budget_seconds is None else float(budget_seconds)
        self._clock = clock
        self._start = clock()
        self._stopped_at: float | None = None
        self._rate_limit_lock = threading.Lock()
        self._rate_limit_spans: list[_ClockSpan] = []
        self._credit_spans: list[_ClockSpan] = []
        self._open_rate_limit_waits = 0
        self.rate_limit_wait_seconds = 0.0

    def elapsed(self) -> float:
        end = self._stopped_at if self._stopped_at is not None else self._clock()
        return max(0.0, end - self._start)

    @property
    def unlimited(self) -> bool:
        return self.budget_seconds is None

    def remaining(self) -> float | None:
        if self.budget_seconds is None:
            return None
        return max(0.0, self.budget_seconds - self.elapsed())

    def has_time_left(self) -> bool:
        remaining = self.remaining()
        return remaining is None or remaining > 0

    def remaining_capped(self, cap: float) -> float:
        remaining = self.remaining()
        return max(0.0, cap) if remaining is None else min(cap, remaining)

    def breached(self) -> bool:
        return self.budget_seconds is not None and self.elapsed() >= self.budget_seconds

    # why: a CI wait credit already contains any rate-limit wait inside it, so only the uncovered part is credited
    def credit(self, seconds: float) -> float:
        requested = max(0.0, seconds)
        credited = requested
        with self._rate_limit_lock:
            if requested > 0 and (self._rate_limit_spans or self._open_rate_limit_waits):
                ended = self._clock()
                credited -= _covered_seconds(ended - requested, ended, self._rate_limit_spans)
                if self._open_rate_limit_waits:
                    self._credit_spans.append((ended - requested, ended))
            self._start += credited
        return credited

    @contextlib.contextmanager
    def crediting_rate_limit_wait(self) -> Generator[None]:
        with self._rate_limit_lock:
            started = self._clock()
            self._open_rate_limit_waits += 1
        try:
            yield
        finally:
            ended = self._clock()
            with self._rate_limit_lock:
                self._open_rate_limit_waits -= 1
                # why: a credit landing while this wait was open already moved the start for the overlap
                credited_spans = self._rate_limit_spans + self._credit_spans
                uncovered = (ended - started) - _covered_seconds(started, ended, credited_spans)
                self._rate_limit_spans.append((started, ended))
                self.rate_limit_wait_seconds += uncovered
                self._start += uncovered

    def stop(self) -> float:
        if self._stopped_at is None:
            self._stopped_at = self._clock()
        return self.elapsed()

    def breach(self) -> "BudgetBreach":
        assert self.budget_seconds is not None, "an unlimited stage never breaches"
        return BudgetBreach(
            stage=self.stage,
            budget_name="stage",
            budget_seconds=self.budget_seconds,
            elapsed_seconds=self.elapsed(),
        )

    def ledger_fields(self) -> dict[str, object]:
        fields: dict[str, object] = {"budget_seconds": self.budget_seconds}
        if self.unlimited:
            fields["budget"] = UNLIMITED
        return fields


def format_stage_summary(stage: str, status: str, elapsed_s: float, budget_s: float | None) -> str:
    budget = UNLIMITED if budget_s is None else f"{minutes_text(budget_s)} min"
    return f"{stage}: {status} ({elapsed_s / _SECONDS_PER_MINUTE:.1f} min / {budget})"


class BudgetBreach(Exception):
    def __init__(self, stage: str, budget_name: str, budget_seconds: float, elapsed_seconds: float) -> None:
        self.stage = stage
        self.budget_name = budget_name
        self.budget_seconds = float(budget_seconds)
        self.elapsed_seconds = float(elapsed_seconds)
        super().__init__(self.describe())

    def describe(self) -> str:
        base = (
            f"{self.stage} {self.budget_name} budget of {self.budget_seconds:.0f} s exceeded "
            f"after {self.elapsed_seconds:.1f} s"
        )
        if self.budget_name == "stall":
            return f"{base} (raise {ENV_TURN_STALL_SECONDS} for long-thinking models)"
        return base


CONTAINER_OVERHEAD_AND_HOST_CHECKS_MARGIN_SECONDS = 60.0

_ACTIVE_STAGE_TIMER: contextvars.ContextVar[StageTimer | None] = contextvars.ContextVar(
    "holon_active_stage_timer", default=None
)


@contextlib.contextmanager
def active_stage_timer(timer: StageTimer) -> Generator[StageTimer]:
    token = _ACTIVE_STAGE_TIMER.set(timer)
    try:
        yield timer
    finally:
        _ACTIVE_STAGE_TIMER.reset(token)


def stage_budget_handdown_env(
    timer: StageTimer | None = None, margin_seconds: float = CONTAINER_OVERHEAD_AND_HOST_CHECKS_MARGIN_SECONDS
) -> dict[str, str]:
    timer = timer if timer is not None else _ACTIVE_STAGE_TIMER.get()
    if timer is None:
        return {}
    if timer.budget_seconds is None:
        return {ENV_STAGE_BUDGET_SECONDS: UNLIMITED}
    margin = min(margin_seconds, timer.budget_seconds / _HANDDOWN_MARGIN_DIVISOR)
    left = max(0.0, timer.budget_seconds - timer.elapsed()) - margin
    if not math.isfinite(left):
        logger.warning("Not handing down %s: the %s stage budget is not finite.", ENV_STAGE_BUDGET_SECONDS, timer.stage)
        return {}
    seconds = max(_MIN_HANDDOWN_SECONDS, math.floor(left))
    return {ENV_STAGE_BUDGET_SECONDS: str(seconds)}
