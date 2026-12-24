from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.github.ci_failure_detail import MAX_STEP_LOOKUPS, STEP_LOOKUP_TIMEOUT_SECONDS, parse_run_id
from sandbox_executor.github_rate_limit_wait import GitHubRateLimitWait

_TimingLookup = Callable[[Mapping[str, Any]], Mapping[str, Any] | None]
_UNSET_TIMESTAMP_YEAR = 1


@dataclass(frozen=True)
class _CheckTiming:
    name: str
    queued_seconds: float
    running_seconds: float


def _instant(timestamp: Any) -> datetime | None:
    if not isinstance(timestamp, str):
        return None
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    # why: gh prints the zero time 0001-01-01T00:00:00Z for a timestamp that is not set
    if parsed.year == _UNSET_TIMESTAMP_YEAR:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _job_named(run: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
    jobs = run.get("jobs")
    listed_jobs = jobs if isinstance(jobs, list) else []
    return next((job for job in listed_jobs if isinstance(job, Mapping) and job.get("name") == name), None)


def _timing_of(run: Any, name: str) -> _CheckTiming | None:
    if not isinstance(run, Mapping):
        return None
    job = _job_named(run, name)
    if job is None:
        return None
    created = _instant(run.get("createdAt"))
    started = _instant(job.get("startedAt"))
    completed = _instant(job.get("completedAt"))
    if created is None or started is None or completed is None:
        return None
    return _CheckTiming(
        name,
        queued_seconds=max(0.0, (started - created).total_seconds()),
        running_seconds=max(0.0, (completed - started).total_seconds()),
    )


def _gh_timing_lookup(
    repo_dir: str, proxy_env: Mapping[str, str], run: Callable[..., Any] = subprocess.run
) -> _TimingLookup:
    env = {**os.environ, **proxy_env, "DOCKER_CLI_HINTS": "false"}

    def lookup(check: Mapping[str, Any]) -> Mapping[str, Any] | None:
        run_id = parse_run_id(check.get("link"))
        if run_id is None:
            return None
        try:
            proc = GitHubRateLimitWait(run)(
                ["gh", "run", "view", run_id, "--json", "createdAt,jobs"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                check=False,
                timeout=STEP_LOOKUP_TIMEOUT_SECONDS,
                env=env,
            )
            if proc.returncode != 0:
                return None
            payload = json.loads(proc.stdout or "")
        # why: the timing only decorates a log line, so a failed read must never fail the wait
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    return lookup


def _timings_of_finished(finished: Sequence[Mapping[str, Any]], lookup: _TimingLookup) -> list[_CheckTiming]:
    runs_by_id: dict[str, Mapping[str, Any] | None] = {}
    timings: list[_CheckTiming] = []
    for check in finished:
        name = str(check.get("name") or "").strip()
        run_id = parse_run_id(check.get("link"))
        if not name or run_id is None:
            continue
        if run_id not in runs_by_id:
            if len(runs_by_id) >= MAX_STEP_LOOKUPS:
                continue
            runs_by_id[run_id] = lookup(check)
        timing = _timing_of(runs_by_id[run_id], name)
        if timing is not None:
            timings.append(timing)
    return timings


def _slowest_suffix(finished: Sequence[Mapping[str, Any]], lookup: _TimingLookup | None) -> str:
    if lookup is None:
        return ""
    timings = _timings_of_finished(finished, lookup)
    if not timings:
        return ""
    slowest = max(timings, key=lambda timing: timing.queued_seconds + timing.running_seconds)
    return f"; slowest check '{slowest.name}' queued {slowest.queued_seconds:.0f}s, ran {slowest.running_seconds:.0f}s"
