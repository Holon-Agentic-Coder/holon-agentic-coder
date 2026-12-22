from __future__ import annotations

import subprocess
import sys
import time

from sandbox_executor.flow.github import ci

from tests.flow.sleep_patch import scoped_sleep_patch, time_with_sleep


def test_module_sleep_is_the_mock_and_other_attributes_stay_real():
    calls: list[float] = []

    def fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    with scoped_sleep_patch("sandbox_executor.flow.github.ci", fake_sleep) as patched:
        assert patched is fake_sleep
        ci.time.sleep(5)
        assert isinstance(ci.time.monotonic(), float)
    assert calls == [5]


def test_real_time_module_is_untouched_and_restored():
    real_sleep = time.sleep
    original = ci.time
    with scoped_sleep_patch("sandbox_executor.flow.github.ci"):
        assert time.sleep is real_sleep
    assert ci.time is original


def test_real_child_does_not_reach_the_mock():
    calls: list[float] = []

    def fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    code = "import time; time.sleep(0.2)"
    with scoped_sleep_patch("sandbox_executor.flow.github.ci", fake_sleep):
        subprocess.run([sys.executable, "-c", code], check=True)
    assert calls == []


def test_time_with_sleep_replaces_only_sleep_and_leaves_the_real_module_alone():
    slept: list[float] = []
    real_sleep = time.sleep

    module = time_with_sleep(slept.append)
    module.sleep(3)

    assert slept == [3]
    assert time.sleep is real_sleep
    assert {name for name, value in vars(time).items() if getattr(module, name) is not value} == {"sleep"}
