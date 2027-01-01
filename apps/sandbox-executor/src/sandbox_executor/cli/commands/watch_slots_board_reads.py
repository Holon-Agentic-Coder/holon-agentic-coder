from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any


class BoardReadSchedule:
    def __init__(self, poll_seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._poll_seconds = poll_seconds
        self._clock = clock
        self._last_read_at = clock()
        self._hub_was_delivering = False

    def note_board_read(self) -> None:
        self._last_read_at = self._clock()

    def should_read_after_wait(self, listener: Any, woken: bool) -> bool:
        if not (hasattr(listener, "consume_board_signals") and hasattr(listener, "hub_delivers_board_events")):
            self._hub_was_delivering = False
            if woken or self._clock() - self._last_read_at >= self._poll_seconds:
                self.note_board_read()
                return True
            return False
        board_event, new_connection = listener.consume_board_signals()
        delivers = listener.hub_delivers_board_events()
        transitioned_to_push = delivers and not self._hub_was_delivering
        self._hub_was_delivering = delivers
        if delivers:
            if board_event or new_connection or transitioned_to_push:
                self.note_board_read()
                return True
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
