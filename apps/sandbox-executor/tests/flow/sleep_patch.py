from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from tests.flow.lookup_patch import _CallSpy


# why: a dotted <module>.time.sleep patch leaks the mock to subprocess, threading and the ledger lock process-wide.
def time_with_sleep(sleep: Any) -> SimpleNamespace:
    module = SimpleNamespace(**vars(time))
    module.sleep = sleep
    return module


@contextmanager
def scoped_sleep_patch(module_path: str, sleep: Any = None) -> Iterator[Any]:
    stub = _CallSpy() if sleep is None else sleep
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f"{module_path}.time", time_with_sleep(stub))
        yield stub
