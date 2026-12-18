from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

QUOTA_EXHAUSTED_CAUSE = "github_quota_exhausted"
BACKOFF_CAUSE = "github_backoff"
DEFAULT_RESERVE_CALLS = 25


@dataclass
class GitHubRequestBudget:
    read_json: Callable[[str], Any]
    remaining_calls: Callable[[], int]
    reserve_calls: int = DEFAULT_RESERVE_CALLS
    cache: dict[str, Any] = field(default_factory=dict)
    exhausted: bool = False
    backed_off: bool = False

    def _refresh_quota_state(self) -> None:
        remaining = self.remaining_calls()
        # why: both flags are recomputed from every reading so a transient dip clears when the quota recovers
        self.exhausted = remaining <= 0
        self.backed_off = 0 < remaining < self.reserve_calls

    def refresh(self) -> None:
        self._refresh_quota_state()

    def fetch(self, key: str) -> Any | None:
        if key in self.cache:
            return self.cache[key]
        self._refresh_quota_state()
        if self.exhausted or self.backed_off:
            return None
        value = self.read_json(key)
        self.cache[key] = value
        return value

    @property
    def idle_cause(self) -> str | None:
        if self.exhausted:
            return QUOTA_EXHAUSTED_CAUSE
        if self.backed_off:
            return BACKOFF_CAUSE
        return None
