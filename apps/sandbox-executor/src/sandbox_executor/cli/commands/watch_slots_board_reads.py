from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any


class BoardReadSchedule:
    def __init__(self, poll_seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._poll_seconds = poll_seconds
        self._clock = clock
        self._last_read_at = clock()

    def note_board_read(self) -> None:
        self._last_read_at = self._clock()

    def should_read_after_wait(self, listener: Any, woken: bool) -> bool:
        if not (hasattr(listener, "consume_board_signals") and hasattr(listener, "hub_delivers_board_events")):
            return woken
        board_event, new_connection = listener.consume_board_signals()
        event_driven = listener.hub_delivers_board_events()
        if board_event or new_connection:
            self.note_board_read()
            return True
        if event_driven:
            return False
        if self._clock() - self._last_read_at >= self._poll_seconds:
            self.note_board_read()
            return True
        return False

    def run_loop(
        self,
        listener: Any,
        sleep: Callable[[float], None],
        board_changed: Callable[[], None],
        run_pass: Callable[[], dict[str, object]],
    ) -> None:
        while True:
            woken = listener.wait(self._poll_seconds, sleep)
            if self.should_read_after_wait(listener, woken):
                board_changed()
            run_pass()
