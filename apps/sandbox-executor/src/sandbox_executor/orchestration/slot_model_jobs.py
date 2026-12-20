from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from sandbox_executor.orchestration.slot_table import SlotRow

JOB_DRAFT_INTENT = "draft_intent"
JOB_VERIFY_ACCEPTANCE = "verify_acceptance"
JOB_DIAGNOSE_HALT = "diagnose_halt"
JOB_KINDS = (JOB_DRAFT_INTENT, JOB_VERIFY_ACCEPTANCE, JOB_DIAGNOSE_HALT)
DEFAULT_JOB_TIMEOUT_SECONDS = 1800.0
REASON_TIMED_OUT = "timed_out"


@dataclass(frozen=True)
class ModelJob:
    kind: str
    card_id: str
    slot_id: str
    agent: str
    model: str
    payload: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class JobResult:
    ok: bool
    detail: str = ""
    written_paths: tuple[str, ...] = ()


class JobQueue(Protocol):
    def submit(self, job: ModelJob) -> str: ...

    def wait(self, job_id: str, timeout_seconds: float) -> JobResult | None: ...


class ModelJobDispatcher:
    def __init__(self, queue: JobQueue, timeout_seconds: float = DEFAULT_JOB_TIMEOUT_SECONDS) -> None:
        self.queue = queue
        self.timeout_seconds = timeout_seconds

    def dispatch(
        self,
        row: SlotRow,
        kind: str,
        card_id: str,
        payload: Mapping[str, object] | None = None,
    ) -> JobResult:
        if kind not in JOB_KINDS:
            raise ValueError(f"unknown model job kind {kind!r}")
        job = ModelJob(kind, card_id, row.slot_id, row.agent, row.model, dict(payload or {}))
        job_id = self.queue.submit(job)
        result = self.queue.wait(job_id, self.timeout_seconds)
        if result is None:
            return JobResult(ok=False, detail=REASON_TIMED_OUT)
        return result
