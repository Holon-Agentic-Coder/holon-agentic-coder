from __future__ import annotations

from collections.abc import Sequence

GATE_SKIP_STEP = "macOS legs skipped"
SKIPPED_BY_GATE_JOB = "skipped_by_gate_job"
MACOS_RUNNER = "macos-latest"


def _steps_of(job: dict[str, object]) -> list[dict[str, object]]:
    steps = job.get("steps")
    return [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []


def gate_job_skipped(jobs: Sequence[dict[str, object]]) -> bool:
    return any(
        step.get("name") == GATE_SKIP_STEP and step.get("conclusion") == "success"
        for job in jobs
        for step in _steps_of(job)
    )


def _is_macos_leg_skipped_at_job_level(job: dict[str, object]) -> bool:
    is_skipped = job.get("status") == "completed" and job.get("conclusion") == "skipped"
    return is_skipped and MACOS_RUNNER in str(job.get("name", ""))


def with_gate_job_skips(jobs: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    proved = gate_job_skipped(jobs)
    return [{**job, SKIPPED_BY_GATE_JOB: proved} if _is_macos_leg_skipped_at_job_level(job) else job for job in jobs]
