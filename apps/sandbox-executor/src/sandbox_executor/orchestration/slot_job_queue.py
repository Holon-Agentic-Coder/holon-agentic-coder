from __future__ import annotations

import json
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from sandbox_executor.orchestration.slot_model_jobs import JobResult, ModelJob

JOB_FILE_SUFFIX = ".job.json"
RESULT_FILE_SUFFIX = ".result.json"
MALFORMED_RESULT = "malformed job result"
_TERMINATE_WAIT_SECONDS = 5.0
_UNSAFE_ID_CHARS = re.compile(r"[^A-Za-z0-9_-]")

Spawn = Callable[[Sequence[str]], subprocess.Popen[bytes]]


def safe_token(text: str) -> str:
    return _UNSAFE_ID_CHARS.sub("-", text)


def _spawn_child(argv: Sequence[str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(list(argv))


@dataclass(frozen=True)
class JobClock:
    now: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    poll_seconds: float = 1.0


def _valid_result(raw: object) -> bool:
    if not isinstance(raw, dict):
        return False
    paths = raw.get("written_paths")
    return (
        isinstance(raw.get("ok"), bool)
        and isinstance(raw.get("detail"), str)
        and isinstance(paths, list)
        and all(isinstance(path, str) for path in paths)
    )


def _parse_result(path: Path) -> JobResult | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not _valid_result(raw):
        return None
    return JobResult(ok=raw["ok"], detail=raw["detail"], written_paths=tuple(raw["written_paths"]))


class CommandJobQueue:
    def __init__(
        self,
        jobs_dir: str | Path,
        command: Sequence[str],
        spawn: Spawn = _spawn_child,
        clock: JobClock | None = None,
    ) -> None:
        self._jobs_dir = Path(jobs_dir)
        self._command = tuple(command)
        self._spawn = spawn
        self._clock = clock if clock is not None else JobClock()
        # why: model-jobs persists across runs, so ids carry a per-queue token to never reuse a past job's files
        self._run_token = uuid.uuid4().hex[:8]
        self._submitted = 0
        self._children: dict[str, subprocess.Popen[bytes]] = {}

    def job_path(self, job_id: str) -> Path:
        return self._jobs_dir / f"{job_id}{JOB_FILE_SUFFIX}"

    def result_path(self, job_id: str) -> Path:
        return self._jobs_dir / f"{job_id}{RESULT_FILE_SUFFIX}"

    def submit(self, job: ModelJob) -> str:
        self._submitted += 1
        job_id = safe_token(f"{job.slot_id}-{job.kind}-{self._run_token}-{self._submitted}")
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        job_path = self.job_path(job_id)
        self.result_path(job_id).unlink(missing_ok=True)
        job_path.write_text(json.dumps({**asdict(job), "payload": dict(job.payload)}, sort_keys=True), encoding="utf-8")
        self._children[job_id] = self._spawn([*self._command, str(job_path), str(self.result_path(job_id))])
        return job_id

    def wait(self, job_id: str, timeout_seconds: float) -> JobResult | None:
        child = self._children.pop(job_id)
        result_path = self.result_path(job_id)
        deadline = self._clock.now() + timeout_seconds
        while True:
            exit_code = child.poll()
            if exit_code is not None:
                return self._exited_result(result_path, exit_code)
            # why: a live child may still be writing, so only a complete valid result ends the wait early
            result = _parse_result(result_path)
            if result is not None:
                _reap(child)
                return result
            if self._clock.now() >= deadline:
                _stop(child)
                return None
            self._clock.sleep(self._clock.poll_seconds)

    @staticmethod
    def _exited_result(result_path: Path, exit_code: int) -> JobResult:
        # why: an exited child's result is final, so an incomplete one is a failed job rather than awaited
        if result_path.exists():
            return _parse_result(result_path) or JobResult(ok=False, detail=MALFORMED_RESULT)
        return JobResult(ok=False, detail=f"job process exited {exit_code} without a result")


def _reap(child: subprocess.Popen[bytes]) -> None:
    try:
        child.wait(timeout=_TERMINATE_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        _stop(child)


def _stop(child: subprocess.Popen[bytes]) -> None:
    child.terminate()
    try:
        child.wait(timeout=_TERMINATE_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
