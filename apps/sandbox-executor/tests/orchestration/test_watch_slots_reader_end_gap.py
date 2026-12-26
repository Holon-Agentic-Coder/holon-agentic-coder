from __future__ import annotations

import threading
from collections.abc import Callable, Iterator

import pytest
from sandbox_executor.orchestration.watch_slots_sync import READER_THREAD_NAME, PushWakeListener
from tests.orchestration.test_watch_slots_sync import (
    BOARD_UPDATE,
    CARD_REPO,
    CHECK_UPDATE,
    HANG_GUARD_SECONDS,
    HEALTHY,
    FakeHub,
    StreamScript,
    live_readers,
    readers_have_ended,
)


class HeldThreadEnd:
    def __init__(self, end_of_thread: Callable[[threading.Thread], None]) -> None:
        self._end_of_thread = end_of_thread
        self._holds_next_reader = True
        self.reached = threading.Event()
        self.released = threading.Event()

    def end(self, thread: threading.Thread) -> None:
        self._end_of_thread(thread)
        if thread.name == READER_THREAD_NAME and self._holds_next_reader:
            self._holds_next_reader = False
            self.reached.set()
            self.released.wait(HANG_GUARD_SECONDS)


@pytest.fixture
def first_reader_end(monkeypatch: pytest.MonkeyPatch) -> Iterator[HeldThreadEnd]:
    # why: Thread._delete takes a thread out of threading.enumerate() while is_alive() is still True, and that moment
    # why: lies between the reader's own note that it ended and the end of its thread
    held = HeldThreadEnd(vars(threading.Thread)["_delete"])
    monkeypatch.setattr(threading.Thread, "_delete", lambda thread: held.end(thread))
    yield held
    held.released.set()


@pytest.fixture
def hub_with_streams(first_reader_end: HeldThreadEnd) -> Iterator[Callable[..., FakeHub]]:
    built: list[FakeHub] = []

    def build(*streams: StreamScript) -> FakeHub:
        built.append(FakeHub(HEALTHY, streams))
        return built[-1]

    yield build
    first_reader_end.released.set()
    for hub in built:
        hub.end_streams()
    assert readers_have_ended()


def test_a_wait_in_the_moment_a_reader_has_ended_but_its_thread_lives_starts_a_new_reader(
    hub_with_streams: Callable[..., FakeHub], first_reader_end: HeldThreadEnd
) -> None:
    hub = hub_with_streams([CHECK_UPDATE], [BOARD_UPDATE])
    listener = PushWakeListener(hub, CARD_REPO)
    sleeps: list[float] = []
    assert listener.wait(60.0, sleeps.append) is False
    assert first_reader_end.reached.wait(HANG_GUARD_SECONDS)
    assert live_readers() == []
    assert listener.wait(60.0, sleeps.append) is True
    assert not first_reader_end.released.is_set()
    assert sleeps == [60.0]
    assert (len(hub.stream_requests), hub.most_open_streams) == (2, 1)


def test_waits_beside_the_lingering_thread_of_an_ended_reader_never_run_two_readers_at_once(
    hub_with_streams: Callable[..., FakeHub], first_reader_end: HeldThreadEnd
) -> None:
    hub = hub_with_streams([], [], [BOARD_UPDATE])
    listener = PushWakeListener(hub)
    sleeps: list[float] = []
    assert listener.wait(60.0, sleeps.append) is False
    assert first_reader_end.reached.wait(HANG_GUARD_SECONDS)
    hub.stream_opened.clear()
    hub.hold_streams_open()
    assert listener.wait(0.0, sleeps.append) is False
    assert hub.stream_opened.wait(HANG_GUARD_SECONDS)
    assert listener.wait(0.0, sleeps.append) is False
    assert listener.wait(0.0, sleeps.append) is False
    assert (len(hub.stream_requests), len(live_readers()), hub.most_open_streams) == (2, 1, 1)
    assert sleeps == [60.0]
