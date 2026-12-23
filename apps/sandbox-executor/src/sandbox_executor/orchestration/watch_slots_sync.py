from __future__ import annotations

import argparse
import math
import subprocess
import time
from collections.abc import Callable, Sequence

from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.superseded_pr_gh import GhRunner

MINIMUM_POLL_SECONDS = 60.0
DEFAULT_POLL_SECONDS = MINIMUM_POLL_SECONDS
BOARD_LISTING_COMMAND = ("project", "item-list")
BOARD_SYNC_SKIPPED = "watch-slots: board sync skipped and no earlier board listing is held"
_SKIPPED_RETURN_CODE = 1

_ListingKey = tuple[str, ...]


def poll_seconds(text: str) -> float:
    refusal = f"must be a finite number of seconds, at least {MINIMUM_POLL_SECONDS}"
    try:
        seconds = float(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(refusal) from error
    if not math.isfinite(seconds) or seconds < MINIMUM_POLL_SECONDS:
        raise argparse.ArgumentTypeError(refusal)
    return seconds


class BoardListingCache:
    def __init__(
        self,
        gh: GhRunner,
        budget: GitHubRequestBudget,
        max_age_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._gh = gh
        self._budget = budget
        self._max_age_seconds = max_age_seconds
        self._clock = clock
        self._last_good: dict[_ListingKey, subprocess.CompletedProcess[str]] = {}
        self._synced_at: dict[_ListingKey, float] = {}
        self._slot_free = True

    def run(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if tuple(args[:2]) != BOARD_LISTING_COMMAND:
            return self._gh(args)
        key = tuple(args)
        if self._is_fresh(key):
            return self._last_good[key]
        if self._sync_cannot_be_used():
            return self._last_good.get(key) or subprocess.CompletedProcess(
                list(args), _SKIPPED_RETURN_CODE, stdout="", stderr=BOARD_SYNC_SKIPPED
            )
        listing = self._gh(args)
        if listing.returncode == 0:
            self._last_good[key] = listing
            self._synced_at[key] = self._clock()
        return listing

    def invalidate(self) -> None:
        self._synced_at = {}

    def note_slot_free(self, slot_free: bool) -> None:
        # why: a listing kept through a period with every slot busy must never be the one a freed slot is filled from
        if slot_free and not self._slot_free:
            self._last_good = {}
            self._synced_at = {}
        self._slot_free = slot_free

    def invalidating(self, gh: GhRunner) -> GhRunner:
        def run_after_invalidating(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
            self.invalidate()
            return gh(args)

        return run_after_invalidating

    def _is_fresh(self, key: _ListingKey) -> bool:
        synced_at = self._synced_at.get(key)
        return synced_at is not None and self._clock() - synced_at < self._max_age_seconds

    def _sync_cannot_be_used(self) -> bool:
        if not self._slot_free:
            return True
        self._budget.refresh()
        return self._budget.idle_cause is not None
