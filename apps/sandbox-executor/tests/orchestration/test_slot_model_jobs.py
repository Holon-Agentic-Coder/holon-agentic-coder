from __future__ import annotations

import pytest
from sandbox_executor.orchestration.slot_model_jobs import (
    DEFAULT_JOB_TIMEOUT_SECONDS,
    JOB_DRAFT_INTENT,
    JOB_KINDS,
    REASON_TIMED_OUT,
    JobResult,
    ModelJob,
    ModelJobDispatcher,
)
from sandbox_executor.orchestration.slot_table import SlotRow


class _RecordingQueue:
    def __init__(self, result: JobResult | None = None) -> None:
        self.calls: list[tuple[str, object]] = []
        self.submitted: list[ModelJob] = []
        self.result = result if result is not None else JobResult(ok=True)
        self.job_id = "job-1"

    def submit(self, job: ModelJob) -> str:
        self.calls.append(("submit", job))
        self.submitted.append(job)
        return self.job_id

    def wait(self, job_id: str, timeout_seconds: float) -> JobResult | None:
        self.calls.append(("wait", (job_id, timeout_seconds)))
        return self.result


class _TimingOutQueue(_RecordingQueue):
    def wait(self, job_id: str, timeout_seconds: float) -> JobResult | None:
        super().wait(job_id, timeout_seconds)
        return None


def _row(slot_id: str = "slot-a", agent: str = "claude", model: str = "opus") -> SlotRow:
    return SlotRow(slot_id, agent, model, "local", (), True)


def test_job_carries_the_slot_rows_own_slot_agent_and_model_with_card_and_payload() -> None:
    queue = _RecordingQueue()
    ModelJobDispatcher(queue).dispatch(_row("slot-b", "codex", "gpt"), JOB_DRAFT_INTENT, "card-7", {"k": "v"})
    assert queue.submitted == [ModelJob(JOB_DRAFT_INTENT, "card-7", "slot-b", "codex", "gpt", {"k": "v"})]


def test_submit_is_called_once_then_wait_once_with_the_job_id_and_dispatcher_timeout() -> None:
    queue = _RecordingQueue()
    ModelJobDispatcher(queue, timeout_seconds=12.5).dispatch(_row(), JOB_DRAFT_INTENT, "card-1")
    assert queue.calls == [("submit", queue.submitted[0]), ("wait", ("job-1", 12.5))]


def test_wait_result_is_returned_unchanged() -> None:
    expected = JobResult(ok=True, detail="done", written_paths=("intents/x.md",))
    result = ModelJobDispatcher(_RecordingQueue(expected)).dispatch(_row(), JOB_DRAFT_INTENT, "card-1")
    assert result is expected


def test_wait_returning_none_gives_a_timed_out_failure() -> None:
    result = ModelJobDispatcher(_TimingOutQueue()).dispatch(_row(), JOB_DRAFT_INTENT, "card-1")
    assert result == JobResult(False, REASON_TIMED_OUT)


def test_unknown_kind_raises_value_error_naming_it_and_submits_nothing() -> None:
    queue = _RecordingQueue()
    with pytest.raises(ValueError, match="bogus"):
        ModelJobDispatcher(queue).dispatch(_row(), "bogus", "card-1")
    assert queue.calls == []


@pytest.mark.parametrize("kind", JOB_KINDS)
def test_each_job_kind_is_accepted(kind: str) -> None:
    queue = _RecordingQueue()
    assert ModelJobDispatcher(queue).dispatch(_row(), kind, "card-1").ok
    assert [job.kind for job in queue.submitted] == [kind]


def test_default_timeout_is_the_module_default() -> None:
    queue = _RecordingQueue()
    ModelJobDispatcher(queue).dispatch(_row(), JOB_DRAFT_INTENT, "card-1")
    assert queue.calls[-1] == ("wait", ("job-1", DEFAULT_JOB_TIMEOUT_SECONDS))
    assert DEFAULT_JOB_TIMEOUT_SECONDS == 1800.0
