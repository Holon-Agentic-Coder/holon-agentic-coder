from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast

import pytest
from sandbox_executor.orchestration import slot_job_queue
from sandbox_executor.orchestration.slot_job_queue import (
    MALFORMED_RESULT,
    CommandJobQueue,
    JobClock,
    Spawn,
)
from sandbox_executor.orchestration.slot_model_jobs import (
    JOB_DRAFT_INTENT,
    JOB_VERIFY_ACCEPTANCE,
    REASON_TIMED_OUT,
    JobResult,
    ModelJob,
    ModelJobDispatcher,
)
from sandbox_executor.orchestration.slot_table import SlotRow

_JOB = ModelJob(JOB_DRAFT_INTENT, "card-1", "slot-1", "agent-1", "model-1", {"writable_paths": ["a.json"]})


class _FakeChild:
    def __init__(self, on_poll: Callable[[], int | None]) -> None:
        self._on_poll = on_poll
        self.terminated = False
        self.waited = False

    def poll(self) -> int | None:
        return self._on_poll()

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        return -15

    def kill(self) -> None:
        raise AssertionError("a child that stops on terminate is never killed")


class _FakeClock:
    def __init__(self) -> None:
        self.time = 0.0

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.time += seconds


class _Spawner:
    def __init__(self, behaviour: Callable[[Sequence[str]], int | None] = lambda argv: None) -> None:
        self.behaviour = behaviour
        self.argvs: list[list[str]] = []
        self.children: list[_FakeChild] = []

    def __call__(self, argv: Sequence[str]) -> _FakeChild:
        self.argvs.append(list(argv))
        child = _FakeChild(lambda: self.behaviour(argv))
        self.children.append(child)
        return child


def _queue(tmp_path: Path, spawner: _Spawner, clock: _FakeClock | None = None) -> CommandJobQueue:
    fake_clock = clock or _FakeClock()
    return CommandJobQueue(
        tmp_path / "jobs",
        ["worker", "--flag"],
        spawn=cast("Spawn", spawner),
        clock=JobClock(now=fake_clock.now, sleep=fake_clock.sleep, poll_seconds=1.0),
    )


def _writes_result(content: str, exit_code: int | None = None) -> Callable[[Sequence[str]], int | None]:
    def behaviour(argv: Sequence[str]) -> int | None:
        Path(argv[-1]).write_text(content, encoding="utf-8")
        return exit_code

    return behaviour


def test_submit_writes_every_job_field_to_the_job_file(tmp_path: Path) -> None:
    queue = _queue(tmp_path, _Spawner())
    job_id = queue.submit(_JOB)
    assert json.loads(queue.job_path(job_id).read_text(encoding="utf-8")) == {
        "kind": JOB_DRAFT_INTENT,
        "card_id": "card-1",
        "slot_id": "slot-1",
        "agent": "agent-1",
        "model": "model-1",
        "payload": {"writable_paths": ["a.json"]},
    }


def test_submit_spawns_the_command_with_the_job_and_result_paths(tmp_path: Path) -> None:
    spawner = _Spawner()
    queue = _queue(tmp_path, spawner)
    job_id = queue.submit(_JOB)
    assert spawner.argvs == [["worker", "--flag", str(queue.job_path(job_id)), str(queue.result_path(job_id))]]


def test_wait_round_trips_the_result_file(tmp_path: Path) -> None:
    result = {"ok": True, "detail": "done", "written_paths": ["a.json", "b.json"]}
    queue = _queue(tmp_path, _Spawner(_writes_result(json.dumps(result))))
    job_id = queue.submit(_JOB)
    assert queue.wait(job_id, 10.0) == JobResult(ok=True, detail="done", written_paths=("a.json", "b.json"))


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        json.dumps({"ok": "yes", "detail": "", "written_paths": []}),
        json.dumps({"ok": True, "detail": 3, "written_paths": []}),
        json.dumps({"ok": True, "detail": "", "written_paths": ["a.json", 7]}),
        json.dumps({"ok": True, "detail": ""}),
        json.dumps(["ok"]),
    ],
)
def test_a_malformed_result_file_is_a_failed_job(tmp_path: Path, content: str) -> None:
    queue = _queue(tmp_path, _Spawner(_writes_result(content, exit_code=0)))
    job_id = queue.submit(_JOB)
    assert queue.wait(job_id, 10.0) == JobResult(ok=False, detail=MALFORMED_RESULT)


def test_a_partly_written_result_is_awaited_while_the_child_runs(tmp_path: Path) -> None:
    full = json.dumps({"ok": True, "detail": "done", "written_paths": []})
    polls: list[int] = []

    def behaviour(argv: Sequence[str]) -> int | None:
        polls.append(1)
        if len(polls) < 3:
            Path(argv[-1]).write_text(full[: len(full) // 2], encoding="utf-8")
            return None
        Path(argv[-1]).write_text(full, encoding="utf-8")
        return 0

    queue = _queue(tmp_path, _Spawner(behaviour))
    job_id = queue.submit(_JOB)
    assert queue.wait(job_id, 10.0) == JobResult(ok=True, detail="done")


def test_a_valid_result_from_a_live_child_is_returned_and_the_child_reaped(tmp_path: Path) -> None:
    spawner = _Spawner(_writes_result(json.dumps({"ok": True, "detail": "", "written_paths": []})))
    queue = _queue(tmp_path, spawner)
    job_id = queue.submit(_JOB)
    assert queue.wait(job_id, 10.0) == JobResult(ok=True)
    assert spawner.children[0].waited


def test_a_stale_result_from_an_earlier_run_is_never_read(tmp_path: Path) -> None:
    stale = json.dumps({"ok": True, "detail": "stale", "written_paths": []})
    earlier = _queue(tmp_path, _Spawner())
    earlier_id = earlier.submit(_JOB)
    earlier.result_path(earlier_id).write_text(stale, encoding="utf-8")
    later = _queue(tmp_path, _Spawner())
    later_id = later.submit(_JOB)
    assert later_id != earlier_id
    assert later.wait(later_id, 2.0) is None


def test_submit_clears_a_pre_existing_result_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(slot_job_queue.uuid, "uuid4", lambda: uuid.UUID(int=0))
    stale = json.dumps({"ok": True, "detail": "stale", "written_paths": []})
    earlier = _queue(tmp_path, _Spawner())
    earlier.result_path(earlier.submit(_JOB)).write_text(stale, encoding="utf-8")
    later = _queue(tmp_path, _Spawner())
    job_id = later.submit(_JOB)
    assert not later.result_path(job_id).exists()
    assert later.wait(job_id, 2.0) is None


def test_a_child_exiting_without_a_result_is_a_failed_job(tmp_path: Path) -> None:
    queue = _queue(tmp_path, _Spawner(lambda argv: 3))
    job_id = queue.submit(_JOB)
    assert queue.wait(job_id, 10.0) == JobResult(ok=False, detail="job process exited 3 without a result")


def test_a_child_writing_its_result_as_it_exits_is_read(tmp_path: Path) -> None:
    result = {"ok": True, "detail": "", "written_paths": []}
    queue = _queue(tmp_path, _Spawner(_writes_result(json.dumps(result), exit_code=0)))
    job_id = queue.submit(_JOB)
    assert queue.wait(job_id, 10.0) == JobResult(ok=True)


def test_a_timeout_on_the_injected_clock_terminates_the_child(tmp_path: Path) -> None:
    clock = _FakeClock()
    spawner = _Spawner()
    queue = _queue(tmp_path, spawner, clock)
    job_id = queue.submit(_JOB)
    assert queue.wait(job_id, 3.0) is None
    assert clock.time == 3.0
    assert spawner.children[0].terminated
    assert spawner.children[0].waited


def test_the_dispatcher_reports_a_timed_out_queue_job_as_timed_out(tmp_path: Path) -> None:
    queue = _queue(tmp_path, _Spawner())
    row = SlotRow("slot-1", "agent-1", "model-1", "local", (), True)
    result = ModelJobDispatcher(queue, timeout_seconds=2.0).dispatch(row, JOB_VERIFY_ACCEPTANCE, "card-1")
    assert result == JobResult(ok=False, detail=REASON_TIMED_OUT)


def test_job_ids_are_unique_and_use_only_safe_characters(tmp_path: Path) -> None:
    queue = _queue(tmp_path, _Spawner())
    unsafe = ModelJob(JOB_DRAFT_INTENT, "card-1", "slot 1/x", "agent-1", "model-1")
    first, second = queue.submit(unsafe), queue.submit(unsafe)
    assert first != second
    assert first.startswith("slot-1-x-draft_intent-")
    assert all(char.isalnum() or char in "_-" for char in first + second)
