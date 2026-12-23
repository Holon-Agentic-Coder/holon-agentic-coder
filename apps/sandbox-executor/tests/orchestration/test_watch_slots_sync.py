from __future__ import annotations

import argparse
import json
import subprocess
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import watch_slots, watch_slots_cards
from sandbox_executor.cli.commands.watch_slots_card_mover import GhProjectCardMover
from sandbox_executor.cli.commands.watch_slots_cards import card_seams
from sandbox_executor.cli.commands.watch_slots_stages import stage_seams
from sandbox_executor.orchestration import SlotLaunchOutcome
from sandbox_executor.orchestration.event_hub_client import HEALTH, EventHubClient, EventHubClientError, HubEndpoint
from sandbox_executor.orchestration.github_budget import (
    BACKOFF_CAUSE,
    DEFAULT_RESERVE_CALLS,
    QUOTA_EXHAUSTED_CAUSE,
    GitHubRequestBudget,
)
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.slot_gate import close_slots, reopen_slots
from sandbox_executor.orchestration.slot_orchestrator import FlowLauncher, OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.watch_slots_sync import (
    BOARD_SYNC_SKIPPED,
    DEFAULT_POLL_SECONDS,
    MINIMUM_POLL_SECONDS,
    READER_THREAD_NAME,
    BoardListingCache,
    PushWakeListener,
    poll_seconds,
    wakes_the_watch_loop,
)
from tests.orchestration.slot_rigs import SlotRig
from tests.orchestration.test_slot_orchestrator_card_moves import StubLauncher
from tests.orchestration.test_watch_slots_table_mode import PAYLOAD

LISTING = ["project", "item-list", "2", "--owner", "owner", "--format", "json", "--limit", "200"]
WIDER_LISTING = [*LISTING[:-1], "450"]
CARD_MOVE = ["api", "graphql", "-f", "query=mutation"]
MAX_AGE_SECONDS = 60.0
CARD_REPO = "owner/repo"
LATEST_SEQ = 41
HEALTHY = {"ok": True, "latest_seq": LATEST_SEQ}
HUB_ABSENT = EventHubClientError("event hub connection error: no such socket")
BOARD_UPDATE = {"seq": 42, "source": "control", "event_type": "board.updated", "repo": CARD_REPO}
WEBHOOK = {"seq": 43, "source": "webhook", "event_type": "pull_request.closed", "repo": CARD_REPO}
CHECK_UPDATE = {"seq": 44, "source": "pr_stream", "event_type": "check_run.completed", "repo": CARD_REPO}
HANG_GUARD_SECONDS = 10.0
StreamScript = Sequence[dict[str, Any]] | EventHubClientError
QUOTA_READING = ["api", "rate_limit"]
BOARD_ITEM = {
    "id": "item-10",
    "status": "Ready",
    "labels": [],
    "content": {"type": "Issue", "number": 10, "repository": CARD_REPO, "body": ""},
}
BOARD_JSON = json.dumps({"items": [BOARD_ITEM]})
CARD_ONE = {"entry_id": "card-1", "files": [], "launch_ready": True}
CARD_TWO = {"entry_id": "card-2", "files": [], "launch_ready": True}
STILL_BLOCKED = [SlotLaunchOutcome("slot-1", "skipped_cap")]
LOW_READINGS = [(0, QUOTA_EXHAUSTED_CAUSE), (1, BACKOFF_CAUSE), (DEFAULT_RESERVE_CALLS - 1, BACKOFF_CAUSE)]


class RecordingGh:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.returncode = 0

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return subprocess.CompletedProcess(list(args), self.returncode, stdout=f"listing {len(self.calls)}", stderr="")

    def listings(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["project", "item-list"]]


class Quota:
    def __init__(self) -> None:
        self.remaining = 5_000
        self.readings = 0

    def read(self) -> int:
        self.readings += 1
        return self.remaining


class CacheRig:
    def __init__(self) -> None:
        self.gh = RecordingGh()
        self.quota = Quota()
        self.now = 1_000.0
        self.budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=self.quota.read)
        self.cache = BoardListingCache(self.gh, self.budget, MAX_AGE_SECONDS, lambda: self.now)


@pytest.mark.parametrize("text", ["59.9", "0", "-60", "nan", "inf", "-inf", "soon", ""])
def test_the_poll_parser_refuses_a_value_that_is_not_a_finite_number_of_at_least_the_minimum(text: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError) as refused:
        poll_seconds(text)
    assert f"at least {MINIMUM_POLL_SECONDS}" in str(refused.value)


@pytest.mark.parametrize(("text", "seconds"), [("60", 60.0), ("60.0", 60.0), ("120.5", 120.5)])
def test_the_poll_parser_accepts_the_minimum_and_larger_values(text: str, seconds: float) -> None:
    assert poll_seconds(text) == seconds


def test_the_default_poll_interval_is_the_sixty_second_minimum() -> None:
    assert (DEFAULT_POLL_SECONDS, MINIMUM_POLL_SECONDS) == (60.0, 60.0)


def test_a_second_read_inside_the_interval_makes_no_gh_call() -> None:
    rig = CacheRig()
    first = rig.cache.run(LISTING)
    rig.now += MAX_AGE_SECONDS - 0.1
    second = rig.cache.run(LISTING)
    assert rig.gh.calls == [LISTING]
    assert second is first
    assert first.stdout == "listing 1"


def test_a_read_at_exactly_the_maximum_age_lists_the_board_again() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.now += MAX_AGE_SECONDS
    assert rig.cache.run(LISTING).stdout == "listing 2"
    assert rig.gh.calls == [LISTING, LISTING]


def test_invalidate_forces_the_next_read_to_list_the_board() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.invalidate()
    assert rig.cache.run(LISTING).stdout == "listing 2"
    assert rig.cache.run(LISTING).stdout == "listing 2"
    assert rig.gh.calls == [LISTING, LISTING]


def test_a_failed_read_is_returned_but_never_stored() -> None:
    rig = CacheRig()
    rig.gh.returncode = 1
    failed = rig.cache.run(LISTING)
    assert failed.returncode == 1
    rig.gh.returncode = 0
    assert rig.cache.run(LISTING).stdout == "listing 2"
    assert rig.gh.calls == [LISTING, LISTING]


def test_a_failed_read_does_not_replace_the_last_good_listing() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.invalidate()
    rig.gh.returncode = 1
    assert rig.cache.run(LISTING).returncode == 1
    rig.cache.note_slot_free(False)
    assert rig.cache.run(LISTING).stdout == "listing 1"


def test_listings_with_different_arguments_are_stored_separately() -> None:
    rig = CacheRig()
    assert rig.cache.run(LISTING).stdout == "listing 1"
    assert rig.cache.run(WIDER_LISTING).stdout == "listing 2"
    assert rig.cache.run(LISTING).stdout == "listing 1"
    assert rig.cache.run(WIDER_LISTING).stdout == "listing 2"
    assert rig.gh.calls == [LISTING, WIDER_LISTING]


def test_storing_a_listing_keeps_the_other_listings_that_are_still_fresh() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.now += MAX_AGE_SECONDS - 0.1
    rig.cache.run(WIDER_LISTING)
    rig.cache.note_slot_free(False)
    assert rig.cache.run(LISTING).stdout == "listing 1"
    assert rig.cache.run(WIDER_LISTING).stdout == "listing 2"


def test_storing_a_listing_drops_the_other_listings_that_are_no_longer_fresh() -> None:
    rig = CacheRig()
    rig.cache.run(WIDER_LISTING)
    rig.now += MAX_AGE_SECONDS
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(False)
    assert rig.cache.run(LISTING).stdout == "listing 2"
    assert rig.cache.run(WIDER_LISTING).returncode != 0
    assert rig.gh.calls == [WIDER_LISTING, LISTING]


def test_a_listing_made_stale_by_a_board_change_is_dropped_once_another_listing_is_stored() -> None:
    rig = CacheRig()
    rig.cache.run(WIDER_LISTING)
    rig.cache.invalidate()
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(False)
    assert rig.cache.run(WIDER_LISTING).returncode != 0
    assert rig.gh.calls == [WIDER_LISTING, LISTING]


def test_a_command_that_is_not_the_board_listing_always_passes_through() -> None:
    rig = CacheRig()
    rig.cache.note_slot_free(False)
    rig.quota.remaining = 0
    assert rig.cache.run(CARD_MOVE).stdout == "listing 1"
    assert rig.cache.run(CARD_MOVE).stdout == "listing 2"
    assert rig.cache.run(["project"]).stdout == "listing 3"
    assert rig.gh.calls == [CARD_MOVE, CARD_MOVE, ["project"]]
    assert rig.quota.readings == 0


def test_no_board_sync_happens_while_no_slot_is_free() -> None:
    rig = CacheRig()
    rig.cache.note_slot_free(False)
    skipped = rig.cache.run(LISTING)
    assert rig.gh.calls == []
    assert (skipped.returncode != 0, skipped.stdout, skipped.stderr) == (True, "", BOARD_SYNC_SKIPPED)
    assert rig.quota.readings == 0


def test_a_full_slot_skip_serves_the_last_good_listing_whatever_its_age() -> None:
    rig = CacheRig()
    first = rig.cache.run(LISTING)
    rig.cache.note_slot_free(False)
    rig.now += 10 * MAX_AGE_SECONDS
    assert rig.cache.run(LISTING) is first
    assert rig.gh.calls == [LISTING]
    assert rig.quota.readings == 1


@pytest.mark.parametrize(("remaining", "cause"), LOW_READINGS)
def test_no_board_sync_happens_while_the_budget_is_low_or_exhausted(remaining: int, cause: str) -> None:
    rig = CacheRig()
    rig.quota.remaining = remaining
    skipped = rig.cache.run(LISTING)
    assert rig.gh.calls == []
    assert (skipped.returncode != 0, skipped.stdout, skipped.stderr) == (True, "", BOARD_SYNC_SKIPPED)
    assert rig.cache.quota_skip_cause() == cause


@pytest.mark.parametrize(("remaining", "cause"), LOW_READINGS)
def test_a_low_budget_skip_serves_the_last_good_listing(remaining: int, cause: str) -> None:
    rig = CacheRig()
    first = rig.cache.run(LISTING)
    rig.cache.invalidate()
    rig.quota.remaining = remaining
    assert rig.cache.run(LISTING) is first
    assert rig.gh.calls == [LISTING]
    assert rig.cache.quota_skip_cause() == cause


def test_a_budget_at_the_reserve_threshold_still_syncs() -> None:
    rig = CacheRig()
    rig.quota.remaining = DEFAULT_RESERVE_CALLS
    assert rig.cache.run(LISTING).returncode == 0
    assert rig.gh.calls == [LISTING]


def test_a_recovered_budget_syncs_again() -> None:
    rig = CacheRig()
    rig.quota.remaining = 0
    assert rig.cache.run(LISTING).returncode != 0
    rig.quota.remaining = 5_000
    assert rig.cache.run(LISTING).stdout == "listing 1"
    assert rig.cache.quota_skip_cause() is None


def test_a_fresh_listing_served_after_a_low_budget_skip_reports_no_quota_cause() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.quota.remaining = 0
    rig.cache.run(WIDER_LISTING)
    assert (rig.cache.quota_skip_cause(), rig.cache.run(LISTING).stdout) == (QUOTA_EXHAUSTED_CAUSE, "listing 1")
    assert rig.cache.quota_skip_cause() is None


def test_the_budget_is_refreshed_once_per_sync_and_never_for_a_fresh_listing() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    assert rig.quota.readings == 1
    rig.cache.run(LISTING)
    rig.cache.run(LISTING)
    assert rig.quota.readings == 1
    rig.cache.invalidate()
    rig.cache.run(LISTING)
    assert rig.quota.readings == 2


def test_a_slot_that_frees_after_a_full_slot_skip_lists_the_board_afresh() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(False)
    rig.cache.invalidate()
    assert rig.cache.run(LISTING).stdout == "listing 1"
    rig.cache.note_slot_free(True)
    assert rig.cache.run(LISTING).stdout == "listing 2"
    assert rig.gh.calls == [LISTING, LISTING]


def test_a_listing_still_fresh_through_a_full_slot_period_is_not_served_to_the_freed_slot() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(False)
    assert rig.cache.run(LISTING).stdout == "listing 1"
    rig.cache.note_slot_free(True)
    assert rig.cache.run(LISTING).stdout == "listing 2"


def test_a_slot_that_frees_while_the_budget_is_low_gets_no_listing_instead_of_the_old_one() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(False)
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(True)
    rig.quota.remaining = DEFAULT_RESERVE_CALLS - 1
    skipped = rig.cache.run(LISTING)
    assert (skipped.returncode != 0, skipped.stdout) == (True, "")
    assert rig.gh.calls == [LISTING]


def test_a_slot_that_stays_free_keeps_its_listing() -> None:
    rig = CacheRig()
    rig.cache.run(LISTING)
    rig.cache.note_slot_free(True)
    rig.cache.run(LISTING)
    assert rig.gh.calls == [LISTING]


def test_the_invalidating_runner_invalidates_and_then_forwards_the_command() -> None:
    rig = CacheRig()
    mover_gh = RecordingGh()
    rig.cache.run(LISTING)
    moved = rig.cache.invalidating(mover_gh)(CARD_MOVE)
    assert (moved.args, moved.stdout) == (CARD_MOVE, "listing 1")
    assert mover_gh.calls == [CARD_MOVE]
    assert rig.cache.run(LISTING).stdout == "listing 2"


class FakeHub(EventHubClient):
    def __init__(self, health: dict[str, Any] | EventHubClientError, streams: Sequence[StreamScript]) -> None:
        super().__init__(read_socket="/fake-hub/never-opened.sock", ctl_socket="/fake-hub/never-opened-ctl.sock")
        self._health = health
        self._streams = list(streams)
        self.health_calls: list[HubEndpoint] = []
        self.stream_requests: list[dict[str, object]] = []
        self.open_streams = 0
        self.most_open_streams = 0
        self.stream_opened = threading.Event()
        self.events_released = threading.Event()
        self.events_consumed = threading.Event()
        self.streams_ended = threading.Event()
        self.events_released.set()
        self.streams_ended.set()

    def hold_streams_open(self) -> None:
        self.events_released.clear()
        self.streams_ended.clear()

    def end_streams(self) -> None:
        self.events_released.set()
        self.streams_ended.set()

    def call(self, endpoint: HubEndpoint, **params: Any) -> dict[str, Any]:
        self.health_calls.append(endpoint)
        if isinstance(self._health, EventHubClientError):
            raise self._health
        return self._health

    def stream_events(
        self, pr_number: int | None = None, since: int = 0, repo: str | None = None, max_events: int | None = None
    ) -> Iterator[dict[str, Any]]:
        self.stream_requests.append({"pr_number": pr_number, "since": since, "repo": repo})
        script = self._streams.pop(0)
        if isinstance(script, EventHubClientError):
            raise script
        self.open_streams += 1
        self.most_open_streams = max(self.most_open_streams, self.open_streams)
        self.stream_opened.set()
        try:
            self.events_released.wait(HANG_GUARD_SECONDS)
            yield from script
            self.events_consumed.set()
            self.streams_ended.wait(HANG_GUARD_SECONDS)
        finally:
            self.open_streams -= 1


def live_readers() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == READER_THREAD_NAME]


def readers_have_ended() -> bool:
    readers = live_readers()
    for reader in readers:
        reader.join(HANG_GUARD_SECONDS)
    return not any(reader.is_alive() for reader in readers)


@pytest.fixture
def hub_with() -> Iterator[Callable[..., FakeHub]]:
    built: list[FakeHub] = []

    def build(*streams: StreamScript, health: dict[str, Any] | EventHubClientError = HEALTHY) -> FakeHub:
        hub = FakeHub(health, streams)
        built.append(hub)
        return hub

    yield build
    for hub in built:
        hub.end_streams()
    assert readers_have_ended()


@pytest.mark.parametrize(
    ("event", "wakes"),
    [
        (BOARD_UPDATE, True),
        (WEBHOOK, True),
        ({"source": "webhook", "event_type": "board.updated"}, True),
        (CHECK_UPDATE, False),
        ({"source": "control", "event_type": "watch.added"}, False),
        ({"source": "pr_stream", "event_type": "webhook"}, False),
        ({}, False),
    ],
)
def test_only_board_updates_and_webhook_events_wake_the_watch_loop(event: dict[str, Any], wakes: bool) -> None:
    assert wakes_the_watch_loop(event) is wakes


def test_building_a_listener_starts_no_reader_and_asks_the_hub_nothing(hub_with: Callable[..., FakeHub]) -> None:
    hub = hub_with([BOARD_UPDATE])
    PushWakeListener(hub, CARD_REPO)
    assert (hub.health_calls, hub.stream_requests, live_readers()) == ([], [], [])


def test_an_absent_hub_makes_every_wait_sleep_the_full_interval(hub_with: Callable[..., FakeHub]) -> None:
    hub = hub_with(health=HUB_ABSENT)
    listener = PushWakeListener(hub)
    sleeps: list[float] = []
    assert listener.wait(60.0, sleeps.append) is False
    assert sleeps == [60.0]
    assert readers_have_ended()
    assert listener.wait(120.0, sleeps.append) is False
    assert sleeps == [60.0, 120.0]
    assert hub.health_calls == [HEALTH, HEALTH]
    assert (hub.stream_requests, hub.most_open_streams) == ([], 0)


def test_a_stream_that_fails_to_connect_falls_back_to_the_full_sleep(hub_with: Callable[..., FakeHub]) -> None:
    hub = hub_with(EventHubClientError("event hub stream error: refused"))
    sleeps: list[float] = []
    assert PushWakeListener(hub).wait(60.0, sleeps.append) is False
    assert sleeps == [60.0]
    assert len(hub.stream_requests) == 1


def test_a_stream_that_ends_after_a_check_update_falls_back_to_the_full_sleep(
    hub_with: Callable[..., FakeHub],
) -> None:
    hub = hub_with([CHECK_UPDATE])
    sleeps: list[float] = []
    assert PushWakeListener(hub).wait(60.0, sleeps.append) is False
    assert sleeps == [60.0]


@pytest.mark.parametrize("health", [{}, {"latest_seq": None}, {"latest_seq": "41"}, {"latest_seq": True}])
def test_a_health_reply_without_an_integer_sequence_opens_no_stream(
    hub_with: Callable[..., FakeHub], health: dict[str, Any]
) -> None:
    hub = hub_with([BOARD_UPDATE], health=health)
    sleeps: list[float] = []
    assert PushWakeListener(hub).wait(60.0, sleeps.append) is False
    assert sleeps == [60.0]
    assert hub.stream_requests == []


@pytest.mark.parametrize("event", [BOARD_UPDATE, WEBHOOK])
def test_a_board_update_or_webhook_event_ends_the_wait_without_sleeping(
    hub_with: Callable[..., FakeHub], event: dict[str, Any]
) -> None:
    hub = hub_with([CHECK_UPDATE, event])
    sleeps: list[float] = []
    assert PushWakeListener(hub, CARD_REPO).wait(60.0, sleeps.append) is True
    assert sleeps == []
    assert hub.stream_requests == [{"pr_number": None, "since": LATEST_SEQ, "repo": CARD_REPO}]


def test_a_listener_without_a_repository_streams_every_repository(hub_with: Callable[..., FakeHub]) -> None:
    hub = hub_with([WEBHOOK])
    assert PushWakeListener(hub).wait(60.0, lambda seconds: None) is True
    assert hub.stream_requests == [{"pr_number": None, "since": LATEST_SEQ, "repo": None}]


def test_events_that_arrive_between_waits_coalesce_into_one_wake(hub_with: Callable[..., FakeHub]) -> None:
    hub = hub_with([BOARD_UPDATE, WEBHOOK, BOARD_UPDATE])
    hub.hold_streams_open()
    listener = PushWakeListener(hub, CARD_REPO)
    sleeps: list[float] = []
    assert listener.wait(0.0, sleeps.append) is False
    hub.events_released.set()
    assert hub.events_consumed.wait(HANG_GUARD_SECONDS)
    assert listener.wait(0.0, sleeps.append) is True
    assert listener.wait(0.0, sleeps.append) is False
    assert sleeps == []


def test_a_wait_never_starts_a_second_reader_while_one_is_reading(hub_with: Callable[..., FakeHub]) -> None:
    hub = hub_with([], [BOARD_UPDATE])
    hub.hold_streams_open()
    listener = PushWakeListener(hub)
    sleeps: list[float] = []
    assert listener.wait(0.0, sleeps.append) is False
    assert hub.stream_opened.wait(HANG_GUARD_SECONDS)
    assert listener.wait(0.0, sleeps.append) is False
    assert listener.wait(0.0, sleeps.append) is False
    assert (len(hub.health_calls), len(hub.stream_requests), len(live_readers())) == (1, 1, 1)
    assert all(reader.daemon for reader in live_readers())
    assert (sleeps, hub.most_open_streams) == ([], 1)


def test_a_later_wait_tries_the_hub_again_after_the_stream_ended(hub_with: Callable[..., FakeHub]) -> None:
    hub = hub_with([CHECK_UPDATE], [BOARD_UPDATE])
    listener = PushWakeListener(hub, CARD_REPO)
    sleeps: list[float] = []
    assert listener.wait(60.0, sleeps.append) is False
    assert readers_have_ended()
    assert listener.wait(60.0, sleeps.append) is True
    assert sleeps == [60.0]
    assert [request["since"] for request in hub.stream_requests] == [LATEST_SEQ, LATEST_SEQ]
    assert hub.most_open_streams == 1


class StopWatching(Exception):
    pass


class StoppingClock:
    def __init__(self, sleeps_allowed: int) -> None:
        self.sleeps: list[float] = []
        self._sleeps_allowed = sleeps_allowed

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if len(self.sleeps) >= self._sleeps_allowed:
            raise StopWatching


class ScriptedListener:
    def __init__(self, wakes: Sequence[bool]) -> None:
        self._wakes = list(wakes)
        self.repos: list[str | None] = []
        self.waits: list[float] = []

    def build(self, hub: object = None, repo: str | None = None) -> ScriptedListener:
        self.repos.append(repo)
        return self

    def wait(self, seconds: float, sleep: Callable[[float], None]) -> bool:
        self.waits.append(seconds)
        if not self._wakes:
            raise StopWatching
        return self._wakes.pop(0)


class TableLoop:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wakes: Sequence[bool] = ()) -> None:
        self.events: list[str] = []
        self.table = str(SlotRig(tmp_path, []).table)
        self.listener = ScriptedListener(wakes)
        seams = OrchestratorSeams(board_changed=lambda: self.events.append("board_changed"))
        monkeypatch.setattr(watch_slots, "card_seams", lambda args, state_dir, stage: seams)
        monkeypatch.setattr(watch_slots, "SlotOrchestrator", lambda **kwargs: SimpleNamespace(run_pass=self.run_pass))
        monkeypatch.setattr(
            watch_slots, "SlotStatusReader", lambda **kwargs: SimpleNamespace(read_status=lambda: PAYLOAD)
        )
        monkeypatch.setattr(watch_slots, "PushWakeListener", self.listener.build)

    def run_pass(self) -> dict[str, object]:
        self.events.append("pass")
        return PAYLOAD


class BoardGh(RecordingGh):
    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        stdout = "5000\n" if list(args[:2]) == QUOTA_READING else BOARD_JSON
        return subprocess.CompletedProcess(list(args), 0, stdout=stdout, stderr="")


def run_watch_slots(*options: str) -> int:
    args = build_parser().parse_args(["watch-slots", *options])
    return args._run(args)


def install_absent_hub(monkeypatch: pytest.MonkeyPatch, hub_with: Callable[..., FakeHub]) -> None:
    hub = hub_with(health=HUB_ABSENT)
    monkeypatch.setattr(watch_slots, "PushWakeListener", lambda client=None, repo=None: PushWakeListener(hub, repo))


def card_seams_over(gh: BoardGh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *options: str) -> OrchestratorSeams:
    monkeypatch.setattr(watch_slots_cards, "worktree_runner", lambda tool, worktree: gh)
    table = str(SlotRig(tmp_path, []).table)
    stage_options = ["--job-command", "python w.py", "--intent-dir", str(tmp_path / "intents")]
    card_options = ["--card-project", "owner/2", "--card-repo", CARD_REPO]
    argv = ["watch-slots", "--slot-table", table, "--target-worktree", str(tmp_path), *stage_options, *card_options]
    args = build_parser().parse_args([*argv, *options])
    seams = card_seams(args, tmp_path / "state", stage_seams(args, tmp_path / "state"))
    assert seams is not None
    return seams


def orchestrator_over(rig: SlotRig, launcher: FlowLauncher, **seams: Any) -> SlotOrchestrator:
    wired = OrchestratorSeams(
        launcher=launcher,
        now=lambda: 1_000.0,
        sleep=lambda seconds: None,
        host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
        read_open_pr_files=lambda: frozenset(),
        **seams,
    )
    return SlotOrchestrator(
        slot_table_path=rig.table, state_dir=rig.state_dir, lease_dir=rig.lease_dir, grace_seconds=5.0, seams=wired
    )


def test_the_poll_flag_defaults_to_the_sixty_second_constant() -> None:
    args = build_parser().parse_args(["watch-slots", "--queue", "queue.json"])
    assert (args.poll_seconds, watch_slots._POLL_SECONDS) == (60.0, 60.0)


@pytest.mark.parametrize("value", ["30", "59.9", "nan", "inf"])
def test_the_poll_flag_refuses_a_value_below_the_minimum_with_a_usage_error(
    value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as usage_error:
        build_parser().parse_args(["watch-slots", "--queue", "queue.json", "--poll-seconds", value])
    assert usage_error.value.code == 2
    assert f"--poll-seconds: must be a finite number of seconds, at least {MINIMUM_POLL_SECONDS}" in (
        capsys.readouterr().err
    )


def test_the_poll_flag_sets_the_fallback_sleep_of_the_table_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hub_with: Callable[..., FakeHub]
) -> None:
    loop = TableLoop(tmp_path, monkeypatch)
    install_absent_hub(monkeypatch, hub_with)
    clock = StoppingClock(sleeps_allowed=2)
    monkeypatch.setattr(watch_slots, "time", clock)
    with pytest.raises(StopWatching):
        run_watch_slots("--slot-table", loop.table, "--poll-seconds", "120")
    assert clock.sleeps == [120.0, 120.0]
    assert loop.events == ["pass", "pass"]


def test_the_poll_flag_sets_the_fallback_sleep_of_the_queue_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hub_with: Callable[..., FakeHub]
) -> None:
    queue = tmp_path / "queue.json"
    queue.write_text(json.dumps([{"slot_id": "slot-1", "files": []}]), encoding="utf-8")
    monkeypatch.setattr(watch_slots, "_schedule_pass", lambda *args: STILL_BLOCKED)
    install_absent_hub(monkeypatch, hub_with)
    clock = StoppingClock(sleeps_allowed=2)
    monkeypatch.setattr(watch_slots, "time", clock)
    with pytest.raises(StopWatching):
        run_watch_slots("--queue", str(queue), "--lease-dir", str(tmp_path / "leases"), "--poll-seconds", "120")
    assert clock.sleeps == [120.0, 120.0]


def test_a_push_wake_marks_the_board_changed_once_before_the_next_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = TableLoop(tmp_path, monkeypatch, wakes=[True, False])
    with pytest.raises(StopWatching):
        run_watch_slots("--slot-table", loop.table, "--card-repo", CARD_REPO)
    assert loop.events == ["pass", "board_changed", "pass", "pass"]
    assert (loop.listener.repos, loop.listener.waits) == ([CARD_REPO], [60.0, 60.0, 60.0])


def test_a_wait_that_ends_without_a_wake_leaves_the_board_listing_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = TableLoop(tmp_path, monkeypatch, wakes=[False, False])
    with pytest.raises(StopWatching):
        run_watch_slots("--slot-table", loop.table)
    assert loop.events == ["pass", "pass", "pass"]
    assert loop.listener.repos == [None]


@pytest.mark.parametrize(("mode", "passes"), [("--once", ["pass"]), ("--status", [])])
def test_a_single_pass_and_a_status_read_build_no_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, passes: list[str]
) -> None:
    loop = TableLoop(tmp_path, monkeypatch)
    assert run_watch_slots("--slot-table", loop.table, mode) == 0
    assert (loop.events, loop.listener.repos, loop.listener.waits) == (passes, [], [])


@pytest.mark.parametrize(
    ("settlement", "changes"),
    [(lambda now: ("closed",), ["board_changed"]), (lambda now: (), []), (None, [])],
    ids=["a pull request was settled", "nothing was settled", "no settlement"],
)
def test_only_a_settlement_with_a_result_marks_the_board_changed(
    settlement: Callable[[float], object] | None, changes: list[str]
) -> None:
    changed: list[str] = []
    orchestrator: Any = SimpleNamespace(run_pass=lambda: PAYLOAD)
    payload = watch_slots._settled_table_pass(orchestrator, settlement, lambda: changed.append("board_changed"))
    assert (payload, changed) == (PAYLOAD, changes)


@pytest.mark.parametrize(("slots", "signals"), [(("slot-1",), [True, False]), (("slot-1", "slot-2"), [True, True])])
def test_the_orchestrator_reports_a_free_slot_until_every_open_slot_is_running(
    tmp_path: Path, slots: tuple[str, ...], signals: list[bool]
) -> None:
    reported: list[bool] = []
    rig = SlotRig(tmp_path, [CARD_ONE], slots)
    orchestrator = orchestrator_over(
        rig, StubLauncher(), read_intent_cards=lambda: tuple(rig.cards), slot_free=reported.append
    )
    orchestrator.run_pass()
    orchestrator.run_pass()
    assert reported == signals


def test_a_launch_and_a_settled_exit_each_mark_the_board_changed_once(tmp_path: Path) -> None:
    changes: list[str] = []
    rig = SlotRig(tmp_path, [CARD_ONE])
    launcher = StubLauncher()
    orchestrator = orchestrator_over(
        rig, launcher, read_intent_cards=lambda: tuple(rig.cards), board_changed=lambda: changes.append("changed")
    )
    orchestrator.run_pass()
    assert len(changes) == 1
    orchestrator.run_pass()
    assert len(changes) == 1
    rig.cards.clear()
    launcher.exit_codes["slot-1"] = 0
    orchestrator.run_pass()
    assert len(changes) == 2


def test_a_launch_that_does_not_survive_leaves_the_board_listing_alone(tmp_path: Path) -> None:
    changes: list[str] = []
    rig = SlotRig(tmp_path, [CARD_ONE])
    orchestrator = orchestrator_over(
        rig,
        StubLauncher(exit_code=1),
        read_intent_cards=lambda: tuple(rig.cards),
        board_changed=lambda: changes.append("changed"),
    )
    orchestrator.run_pass()
    assert changes == []


def test_a_freed_slot_is_filled_from_a_new_listing_and_never_from_the_one_kept_while_full(tmp_path: Path) -> None:
    gh = RecordingGh()
    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 5_000)
    cache = BoardListingCache(gh, budget, MAX_AGE_SECONDS, lambda: 1_000.0)
    ready_cards = {"listing 1": (CARD_ONE,), "listing 2": (CARD_TWO,)}
    rig = SlotRig(tmp_path, [])
    launcher = StubLauncher()
    orchestrator = orchestrator_over(
        rig,
        launcher,
        read_intent_cards=lambda: ready_cards.get(cache.run(LISTING).stdout, ()),
        slot_free=cache.note_slot_free,
        board_changed=cache.invalidate,
        budget=budget,
    )
    assert orchestrator.run_pass()["slots"][0]["entry_id"] == "card-1"
    orchestrator.run_pass()
    assert gh.calls == [LISTING]
    launcher.exit_codes["slot-1"] = 0
    assert orchestrator.run_pass()["slots"][0]["entry_id"] == "card-2"
    assert gh.calls == [LISTING, LISTING]
    assert [row["entry_id"] for row in rig.ledger_rows("launch")] == ["card-1", "card-2"]


def test_a_slot_reopened_between_the_card_read_and_the_fill_is_not_filled_from_the_listing_kept_while_full(
    tmp_path: Path,
) -> None:
    gh = RecordingGh()
    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 5_000)
    cache = BoardListingCache(gh, budget, MAX_AGE_SECONDS, lambda: 1_000.0)
    ready_cards = {"listing 1": (CARD_ONE,), "listing 2": (CARD_TWO,)}
    rig = SlotRig(tmp_path, [])
    launcher = StubLauncher()

    def read_cards_then_reopen_the_slot() -> tuple[dict[str, object], ...]:
        cards = ready_cards.get(cache.run(LISTING).stdout, ())
        reopen_slots(rig.state_dir, ["slot-1"])
        return cards

    orchestrator = orchestrator_over(
        rig,
        launcher,
        read_intent_cards=read_cards_then_reopen_the_slot,
        slot_free=cache.note_slot_free,
        board_changed=cache.invalidate,
        budget=budget,
    )
    orchestrator.run_pass()
    close_slots(rig.state_dir, ["slot-1"])
    launcher.exit_codes["slot-1"] = 0
    orchestrator.run_pass()
    assert gh.calls == [LISTING]
    assert [row["entry_id"] for row in rig.ledger_rows("launch")] == ["card-1"]
    assert orchestrator.run_pass()["slots"][0]["entry_id"] == "card-2"
    assert gh.calls == [LISTING, LISTING]
    assert [row["entry_id"] for row in rig.ledger_rows("launch")] == ["card-1", "card-2"]


@pytest.mark.parametrize(("low_reading", "cause"), LOW_READINGS)
def test_a_card_read_served_under_a_low_budget_fills_no_slot_when_the_budget_recovers_before_the_fill(
    tmp_path: Path, low_reading: int, cause: str
) -> None:
    rig = SlotRig(tmp_path, [])
    listings = CacheRig()
    ready_cards = {"listing 1": (CARD_ONE,), "listing 2": (CARD_TWO,)}
    card_read_readings = [5_000, low_reading, 5_000]
    launcher = StubLauncher()

    def read_cards_under_the_scripted_reading() -> tuple[dict[str, object], ...]:
        listings.quota.remaining = card_read_readings.pop(0)
        cards = ready_cards.get(listings.cache.run(LISTING).stdout, ())
        listings.quota.remaining = 5_000
        return cards

    orchestrator = orchestrator_over(
        rig,
        launcher,
        read_intent_cards=read_cards_under_the_scripted_reading,
        slot_free=listings.cache.note_slot_free,
        board_changed=listings.cache.invalidate,
        card_read_idle_cause=listings.cache.quota_skip_cause,
        budget=listings.budget,
    )
    orchestrator.run_pass()
    launcher.exit_codes["slot-1"] = 0
    orchestrator.run_pass()
    assert listings.gh.calls == [LISTING]
    assert [row["cause"] for row in rig.ledger_rows("idle")] == [cause]
    assert [row["entry_id"] for row in rig.ledger_rows("launch")] == ["card-1"]
    assert orchestrator.run_pass()["slots"][0]["entry_id"] == "card-2"
    assert listings.gh.calls == [LISTING, LISTING]


def test_two_card_reads_inside_the_interval_list_the_board_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = BoardGh()
    seams = card_seams_over(gh, tmp_path, monkeypatch)
    assert [card["entry_id"] for card in seams.read_intent_cards()] == ["10"]
    assert [card["entry_id"] for card in seams.read_intent_cards()] == ["10"]
    assert len(gh.listings()) == 1


def test_a_card_move_makes_the_next_card_read_list_the_board_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = BoardGh()
    seams = card_seams_over(gh, tmp_path, monkeypatch)
    seams.read_intent_cards()
    assert isinstance(seams.card_mover, GhProjectCardMover)
    seams.card_mover.gh(CARD_MOVE)
    seams.read_intent_cards()
    assert len(gh.listings()) == 2
    assert CARD_MOVE in gh.calls


def test_the_card_seams_carry_the_slot_and_board_signals_to_the_listing_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = BoardGh()
    seams = card_seams_over(gh, tmp_path, monkeypatch)
    seams.read_intent_cards()
    seams.board_changed()
    seams.read_intent_cards()
    assert len(gh.listings()) == 2
    seams.slot_free(False)
    seams.board_changed()
    assert [card["entry_id"] for card in seams.read_intent_cards()] == ["10"]
    assert len(gh.listings()) == 2


def test_a_status_read_lists_the_live_board_every_time_and_reads_no_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = BoardGh()
    seams = card_seams_over(gh, tmp_path, monkeypatch, "--status")
    seams.read_intent_cards()
    seams.read_intent_cards()
    assert len(gh.listings()) == 2
    assert [call for call in gh.calls if call[:2] == QUOTA_READING] == []
