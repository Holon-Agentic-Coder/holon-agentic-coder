from __future__ import annotations

import argparse
import math
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from sandbox_executor.orchestration.event_hub_client import HEALTH, EventHubClient, EventHubClientError
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.superseded_pr_gh import GhRunner

MINIMUM_POLL_SECONDS = 60.0
DEFAULT_POLL_SECONDS = MINIMUM_POLL_SECONDS
BOARD_LISTING_COMMAND = ("project", "item-list")
BOARD_SYNC_SKIPPED = "watch-slots: board sync skipped and no earlier board listing is held"
_SKIPPED_RETURN_CODE = 1
BOARD_UPDATED_EVENT = "board.updated"
WEBHOOK_SOURCE = "webhook"
READER_THREAD_NAME = "watch-slots-push-wake"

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
        self._quota_skip_cause: str | None = None

    def run(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if tuple(args[:2]) != BOARD_LISTING_COMMAND:
            return self._gh(args)
        key = tuple(args)
        self._quota_skip_cause = None
        if self._is_fresh(key):
            return self._last_good[key]
        if self._sync_cannot_be_used():
            return self._last_good.get(key) or subprocess.CompletedProcess(
                list(args), _SKIPPED_RETURN_CODE, stdout="", stderr=BOARD_SYNC_SKIPPED
            )
        listing = self._gh(args)
        if listing.returncode == 0:
            self._keep_only_fresh_listings()
            self._last_good[key] = listing
            self._synced_at[key] = self._clock()
        return listing

    def invalidate(self) -> None:
        self._synced_at = {}

    def quota_skip_cause(self) -> str | None:
        return self._quota_skip_cause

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

    def _keep_only_fresh_listings(self) -> None:
        # why: a board beyond one page is listed under a new limit each time its size changes, so without this
        # why: a long-running watch would hold one whole listing per size the board ever had
        fresh = [key for key in self._last_good if self._is_fresh(key)]
        self._last_good = {key: self._last_good[key] for key in fresh}
        self._synced_at = {key: self._synced_at[key] for key in fresh}

    def _is_fresh(self, key: _ListingKey) -> bool:
        synced_at = self._synced_at.get(key)
        return synced_at is not None and self._clock() - synced_at < self._max_age_seconds

    def _sync_cannot_be_used(self) -> bool:
        if not self._slot_free:
            return True
        self._budget.refresh()
        self._quota_skip_cause = self._budget.idle_cause
        return self._quota_skip_cause is not None


def wakes_the_watch_loop(event: Mapping[str, Any]) -> bool:
    return event.get("event_type") == BOARD_UPDATED_EVENT or event.get("source") == WEBHOOK_SOURCE


class PushWakeListener:
    def __init__(self, hub: EventHubClient | None = None, repo: str | None = None) -> None:
        self._hub = hub if hub is not None else EventHubClient()
        self._repo = repo
        self._state_changed = threading.Condition()
        self._wake_pending = False
        self._reading = False

    def wait(self, seconds: float, sleep: Callable[[float], None]) -> bool:
        with self._state_changed:
            # why: a thread stays alive for a moment after its reader noted its end, so only that note tells whether a
            # why: reader still runs; two readers never run at once
            if not self._reading:
                self._start_reader()
            self._state_changed.wait_for(lambda: self._wake_pending or not self._reading, timeout=seconds)
            woken, reading = self._wake_pending, self._reading
            self._wake_pending = False
        if not woken and not reading:
            sleep(seconds)
        return woken

    def _start_reader(self) -> None:
        threading.Thread(target=self._read_hub_events, name=READER_THREAD_NAME, daemon=True).start()
        # why: the caller holds the lock the reader needs to note its end, so this note never overwrites that one
        self._reading = True

    def _read_hub_events(self) -> None:
        try:
            latest_seq = self._hub.call(HEALTH).get("latest_seq")
            if not isinstance(latest_seq, int) or isinstance(latest_seq, bool):
                return
            for event in self._hub.stream_events(since=latest_seq, repo=self._repo):
                if wakes_the_watch_loop(event):
                    self._note_wake()
        except EventHubClientError:
            # why: an absent or closed hub is the expected fallback, where the waiting loop sleeps the poll interval
            return
        finally:
            self._note_reader_ended()

    def _note_wake(self) -> None:
        with self._state_changed:
            self._wake_pending = True
            self._state_changed.notify_all()

    def _note_reader_ended(self) -> None:
        with self._state_changed:
            self._reading = False
            self._state_changed.notify_all()
