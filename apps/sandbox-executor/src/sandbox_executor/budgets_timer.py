import contextlib
import contextvars
import logging
import math
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass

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


def _overlap_seconds(started: float, ended: float, merged_spans: list[_ClockSpan]) -> float:
    overlap = 0.0
    for span_start, span_end in merged_spans:
        overlap += max(0.0, min(ended, span_end) - max(started, span_start))
    return overlap


def _merge_span(merged_spans: list[_ClockSpan], started: float, ended: float) -> float:
    if ended <= started:
        return 0.0
    newly_covered = (ended - started) - _overlap_seconds(started, ended, merged_spans)
    touching = [span for span in merged_spans if span[0] <= ended and span[1] >= started]
    apart = [span for span in merged_spans if span not in touching]
    joined = (min([started, *(span[0] for span in touching)]), max([ended, *(span[1] for span in touching)]))
    merged_spans[:] = sorted([*apart, joined])
    return newly_covered


@dataclass
class OutsideBudgetCredit:
    credited_seconds: float = 0.0


class StageTimer:
    def __init__(self, stage: str, budget_seconds: float | None, clock: Clock = time.monotonic) -> None:
        self.stage = stage
        self.budget_seconds = None if budget_seconds is None else float(budget_seconds)
        self._clock = clock
        self._start = clock()
        self._stopped_at: float | None = None
        self._spans_lock = threading.Lock()
        self._credited_spans: list[_ClockSpan] = []
        self._rate_limit_spans: list[_ClockSpan] = []
        self._running_wait_starts: list[float] = []

    def elapsed(self) -> float:
        if self._stopped_at is not None:
            return max(0.0, self._stopped_at - self._start)
        now = self._clock()
        with self._spans_lock:
            running = self._running_uncredited_seconds(now)
        return max(0.0, now - self._start - running)

    def _running_uncredited_seconds(self, now: float) -> float:
        if not self._running_wait_starts:
            return 0.0
        earliest = min(self._running_wait_starts)
        return max(0.0, (now - earliest) - _overlap_seconds(earliest, now, self._credited_spans))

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

    @property
    def credited_seconds(self) -> float:
        with self._spans_lock:
            return sum(span_end - span_start for span_start, span_end in self._credited_spans)

    @property
    def rate_limit_wait_seconds(self) -> float:
        with self._spans_lock:
            return sum(span_end - span_start for span_start, span_end in self._rate_limit_spans)

    def _credit_span(self, started: float, ended: float, *, rate_limit: bool = False) -> float:
        # why: a span ending after stop() is clipped there, so a post-stop wait never changes the frozen elapsed time
        clipped_end = ended if self._stopped_at is None else min(ended, self._stopped_at)
        with self._spans_lock:
            if rate_limit:
                _merge_span(self._rate_limit_spans, started, clipped_end)
            newly_covered = _merge_span(self._credited_spans, started, clipped_end)
            self._start += newly_covered
        return newly_covered

    # why: every caller credits a span that ends now; only the part not already credited by anyone moves the start
    def credit(self, seconds: float) -> float:
        if seconds <= 0:
            return 0.0
        ended = self._clock()
        return self._credit_span(ended - seconds, ended)

    @contextlib.contextmanager
    def crediting_rate_limit_wait(self) -> Generator[None]:
        started = self._clock()
        try:
            yield
        finally:
            self._credit_span(started, self._clock(), rate_limit=True)

    # why: a CI wait that will be credited must not shrink the iteration time left while it runs
    @contextlib.contextmanager
    def marking_running_outside_budget_wait(self) -> Generator[float]:
        started = self._clock()
        with self._spans_lock:
            self._running_wait_starts.append(started)
        try:
            yield started
        finally:
            with self._spans_lock:
                self._running_wait_starts.remove(started)

    @contextlib.contextmanager
    def excluding_outside_budget_wait(self) -> Generator[OutsideBudgetCredit]:
        record = OutsideBudgetCredit()
        with self.marking_running_outside_budget_wait() as started:
            try:
                yield record
            finally:
                record.credited_seconds = self._credit_span(started, self._clock())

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
