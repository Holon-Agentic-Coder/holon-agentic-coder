from __future__ import annotations

import re
from collections.abc import Sequence

GATE_SKIP_STEP = "macOS legs skipped"
SKIPPED_BY_GATE_JOB = "skipped_by_gate_job"
MACOS_RUNNER = "macos-latest"
SHARD_LABEL_PATTERN = re.compile(r"^shard (\d+) of (\d+)$")
SHARDED_ROLLUP_JOBS = frozenset({"unit-shard", "Workspace survival shard"})
ROLLUP_TO_SHARD_JOB = {
    ("unit", "ubuntu-latest"): "unit-shard",
    ("Workspace survival", "ubuntu-latest"): "Workspace survival shard",
}


def required_shard_labels(job_name: str, os_name: str) -> tuple[str, ...] | None:
    if job_name not in SHARDED_ROLLUP_JOBS:
        return None
    match = SHARD_LABEL_PATTERN.fullmatch(os_name.strip())
    if match is None:
        return ()
    shard, total = int(match.group(1)), int(match.group(2))
    if not (1 <= shard <= total and total >= 2):
        return ()
    return tuple(f"shard {index} of {total}" for index in range(1, total + 1))


def has_shard_jobs(jobs: Sequence[dict[str, object]], shard_job_name: str) -> bool:
    prefix = f"{shard_job_name} ("
    return any(str(job.get("name", "")).startswith(prefix) for job in jobs)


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
