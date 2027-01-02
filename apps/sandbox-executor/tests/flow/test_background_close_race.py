from __future__ import annotations

import dataclasses
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_measurement import TestMeasurement, run_in_process_group
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.background_measurement_record import worktree_execution_rows
from sandbox_executor.flow.review.background_stage_lifetime import (
    close_stage_measurement,
    ensure_stage_measurement,
    stage_measurement,
)
from sandbox_executor.flow.review.background_test_measurement import BackgroundSuite

from tests.flow.helpers import (
    DEFERRED_EXECUTION_BRANCH,
    SUITE_PASSED,
    StubSuiteSpawns,
    _git,
    deferred_review_context,
)

SUITE_FAILED = TestMeasurement(0.9, 9, 1, 0, 1, None, "FAILED tests/test_a.py::test_x", seconds=5.0)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", DEFERRED_EXECUTION_BRANCH)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _background_pass_rates(context: FlowContext) -> list[float | None]:
    rows = worktree_execution_rows(context)
    return [row["test_pass_rate"] for row in rows if row.get("test_measurement") == "background"]


def _on_join(context: FlowContext, monkeypatch: pytest.MonkeyPatch, action: Any) -> None:
    measurement = stage_measurement(context)
    assert measurement is not None and measurement._thread is not None
    join = measurement._thread.join

    def join_after_the_action(timeout: float | None = None) -> None:
        action()
        join(timeout)

    monkeypatch.setattr(measurement._thread, "join", join_after_the_action)


@pytest.mark.parametrize("outcome", [SUITE_PASSED, SUITE_FAILED], ids=["passed", "failed"])
def test_a_suite_that_has_ended_is_recorded_and_reused_although_its_thread_is_still_busy_at_the_close(
    repo: Path,
    background_suite_spawns: StubSuiteSpawns,
    monkeypatch: pytest.MonkeyPatch,
    outcome: TestMeasurement,
) -> None:
    process_ended, thread_may_end = threading.Event(), threading.Event()
    suite_runs: list[str] = []

    def measure(checkout: str, *, runner: Any, **_options: Any) -> TestMeasurement:
        suite_runs.append(checkout)
        ended = runner([sys.executable, "-c", f"raise SystemExit({outcome.exit_code})"], checkout, 30.0, None)
        assert ended.returncode == outcome.exit_code
        process_ended.set()
        assert thread_may_end.wait(30)
        return outcome

    def suite() -> BackgroundSuite:
        stub = background_suite_spawns.suite()
        return dataclasses.replace(stub, measure=measure, session=run_in_process_group)

    context = deferred_review_context(repo)
    ensure_stage_measurement(context, str(repo), suite)
    assert process_ended.wait(30)
    _on_join(context, monkeypatch, thread_may_end.set)
    close_stage_measurement(context)

    assert _background_pass_rates(context) == [outcome.rate]
    resumed = ensure_stage_measurement(context, str(repo), suite)
    reused = resumed.finished_result() if resumed is not None else None
    close_stage_measurement(context)
    assert reused is not None and (reused.passed, reused.measurement.rate) == (outcome is SUITE_PASSED, outcome.rate)
    assert len(suite_runs) == 1


def test_a_suite_that_still_runs_at_the_close_is_killed_without_waiting_for_it(
    repo: Path, background_suite_spawns: StubSuiteSpawns, monkeypatch: pytest.MonkeyPatch
) -> None:
    background_suite_spawns.finished = False
    spawned = threading.Event()
    session = background_suite_spawns.session

    def signalling_session(*args: Any, on_spawn: Any) -> Any:
        def signal_spawn(process: Any) -> None:
            on_spawn(process)
            spawned.set()

        return session(*args, on_spawn=signal_spawn)

    monkeypatch.setattr(background_suite_spawns, "session", signalling_session)
    context = deferred_review_context(repo)
    ensure_stage_measurement(context, str(repo), background_suite_spawns.suite)
    assert spawned.wait(30)
    _on_join(context, monkeypatch, lambda: background_suite_spawns.events.append("join"))
    close_stage_measurement(context)

    assert background_suite_spawns.events == ["suite", "spawn 4242", "kill 4242", "join"]
    assert _background_pass_rates(context) == []
