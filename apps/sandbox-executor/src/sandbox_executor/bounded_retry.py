from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

MAX_ATTEMPTS = 3
RETRY_WAITS_SECONDS: tuple[float, ...] = (5.0, 15.0)


@dataclass(frozen=True)
class FailedAttempt:
    number: int
    waited: float
    next_wait: float | None


@dataclass(frozen=True)
class BoundedRetry:
    retried_errors: tuple[type[Exception], ...]
    on_failure: Callable[[Exception, FailedAttempt], None]
    sleep: Callable[[float], None]
    max_attempts: int = MAX_ATTEMPTS
    waits: tuple[float, ...] = RETRY_WAITS_SECONDS

    def wait_after(self, attempt: int) -> float | None:
        if attempt >= self.max_attempts:
            return None
        return self.waits[min(attempt, len(self.waits)) - 1] if self.waits else 0.0

    def run[ResultT](self, action: Callable[[int], ResultT]) -> ResultT:
        attempt, waited = 1, 0.0
        while True:
            try:
                return action(attempt)
            except self.retried_errors as error:
                wait = self.wait_after(attempt)
                self.on_failure(error, FailedAttempt(attempt, waited, wait))
                if wait is None:
                    raise
            self.sleep(wait)
            waited += wait
            attempt += 1
