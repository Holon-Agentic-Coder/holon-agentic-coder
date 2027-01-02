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
from sandbox_executor.orchestration.project_board_rest import RestBoardResult
from sandbox_executor.orchestration.superseded_pr_gh import GhRunner

MINIMUM_POLL_SECONDS = 60.0
DEFAULT_POLL_SECONDS = MINIMUM_POLL_SECONDS
BOARD_LISTING_COMMAND = ("project", "item-list")
BOARD_SYNC_SKIPPED = "watch-slots: board sync skipped and no earlier board listing is held"
_SKIPPED_RETURN_CODE = 1
BOARD_UPDATED_EVENT = "board.updated"
WEBHOOK_SOURCE = "webhook"
BOARD_WEBHOOK_EVENTS = frozenset({"projects_v2_item", "issues"})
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
        self._board_items: list[Any] | None = None
        self._board_synced_at: float | None = None
        self._board_quota_cause: str | None = None
        self._last_rest_refusal: str | None = None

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

    def read_board(
        self,
        read_rest: Callable[[], RestBoardResult],
        read_fallback: Callable[[], list[Any] | None],
        report: Callable[[str], None],
    ) -> list[Any] | None:
        if self._board_synced_at is not None and self._clock() - self._board_synced_at < self._max_age_seconds:
            self._quota_skip_cause = self._board_quota_cause
            return self._board_items
        if not self._slot_free:
            self._quota_skip_cause = None
            return self._board_items
        self._quota_skip_cause = None
        self._board_quota_cause = None
        rest = read_rest()
        if rest.items is not None:
            self._last_rest_refusal = None
            self._board_items = rest.items
            self._board_synced_at = self._clock()
            return rest.items
        return self._read_board_fallback(rest.refusal_reason or "unknown error", read_fallback, report)

    def _read_board_fallback(
        self,
        reason: str,
        read_fallback: Callable[[], list[Any] | None],
        report: Callable[[str], None],
    ) -> list[Any] | None:
        if reason != self._last_rest_refusal:
            report(f"watch-slots: REST board read refused ({reason}); using project item-list")
            self._last_rest_refusal = reason
        if self._sync_cannot_be_used():
            self._board_quota_cause = self._quota_skip_cause
            self._board_synced_at = self._clock()
            return self._board_items
        fallback_items = read_fallback()
        if fallback_items is not None:
            self._board_items = fallback_items
        self._board_synced_at = self._clock()
        return fallback_items if fallback_items is not None else self._board_items

    def invalidate(self) -> None:
        self._synced_at = {}
        self._board_synced_at = None

    def quota_skip_cause(self) -> str | None:
        return self._quota_skip_cause

    def note_slot_free(self, slot_free: bool) -> None:
        # why: a listing kept through a period with every slot busy must never be the one a freed slot is filled from
        if slot_free and not self._slot_free:
            self._last_good = {}
            self._synced_at = {}
            self._board_items = None
            self._board_synced_at = None
            self._board_quota_cause = None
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


def is_board_event(event: Mapping[str, Any]) -> bool:
    return event.get("event_type") == BOARD_UPDATED_EVENT or (
        event.get("source") == WEBHOOK_SOURCE and event.get("event_type") in BOARD_WEBHOOK_EVENTS
    )


def health_delivers_board_events(health: Mapping[str, Any], repo: str | None) -> bool:
    if not repo:
        return False
    webhook = health.get("webhook")
    return isinstance(webhook, Mapping) and webhook.get("mode") == "push" and webhook.get("repo") == repo


class PushWakeListener:
    def __init__(self, hub: EventHubClient | None = None, repo: str | None = None) -> None:
        self._hub = hub if hub is not None else EventHubClient()
        self._repo = repo
        self._state_changed = threading.Condition()
        self._wake_pending = False
        self._board_event_pending = False
        self._new_connection_pending = False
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

    def consume_board_signals(self) -> tuple[bool, bool]:
        with self._state_changed:
            signals = (self._board_event_pending, self._new_connection_pending)
            self._board_event_pending = False
            self._new_connection_pending = False
            return signals

    def hub_delivers_board_events(self) -> bool:
        with self._state_changed:
            reading = self._reading
        if not reading or not self._repo:
            return False
        try:
            health = self._hub.call(HEALTH)
        except EventHubClientError:
            return False
        return health_delivers_board_events(health, self._repo)

    def _start_reader(self) -> None:
        threading.Thread(target=self._read_hub_events, name=READER_THREAD_NAME, daemon=True).start()
        # why: the caller holds the lock the reader needs to note its end, so this note never overwrites that one
        self._reading = True

    def _read_hub_events(self) -> None:
        try:
            health = self._hub.call(HEALTH)
            latest_seq = health.get("latest_seq")
            if not isinstance(latest_seq, int) or isinstance(latest_seq, bool):
                return
            stream = self._hub.stream_events(since=latest_seq, repo=self._repo)
            self._note_connected(health_delivers_board_events(health, self._repo))
            for event in stream:
                if is_board_event(event):
                    self._note_wake(board_event=True)
                elif wakes_the_watch_loop(event):
                    self._note_wake(board_event=False)
        except EventHubClientError:
            # why: an absent or closed hub is the expected fallback, where the waiting loop sleeps the poll interval
            return
        finally:
            self._note_reader_ended()

    def _note_connected(self, delivers_board_events: bool) -> None:
        with self._state_changed:
            if delivers_board_events:
                self._new_connection_pending = True
                self._wake_pending = True
                self._state_changed.notify_all()

    def _note_wake(self, *, board_event: bool = False) -> None:
        with self._state_changed:
            self._wake_pending = True
            if board_event:
                self._board_event_pending = True
            self._state_changed.notify_all()

    def _note_reader_ended(self) -> None:
        with self._state_changed:
            self._reading = False
            self._state_changed.notify_all()
