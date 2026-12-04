from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest


# why: a dotted <module>.time.sleep patch leaks the mock to subprocess, threading and the ledger lock process-wide.
class _ScopedTime:
    def __init__(self, sleep: Any) -> None:
        self.sleep = sleep

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


class _RecordingSleep:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append((args, kwargs))

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def assert_not_called(self) -> None:
        assert not self.calls, f"expected no sleep calls, got {self.calls!r}"


@contextmanager
def scoped_sleep_patch(module_path: str, sleep: Any = None) -> Iterator[Any]:
    stub = _RecordingSleep() if sleep is None else sleep
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f"{module_path}.time", _ScopedTime(stub))
        yield stub
