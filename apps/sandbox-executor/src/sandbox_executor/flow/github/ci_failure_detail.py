from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from sandbox_executor.github_rate_limit_wait import GitHubRateLimitWait

logger = logging.getLogger(__name__)

TIMING_GATE_STEP_PREFIX = "CI Timing Gate"
# why: the Workspace survival and build-images jobs run the same gate script in a step named only "Timing gate".
TIMING_GATE_STEP_NAMES = frozenset({"Timing gate"})
_ROLLUP_SHARD_PREFIXES: dict[str, str] = {
    "unit (ubuntu-latest)": "unit-shard (ubuntu-latest, ",
    "Workspace survival (ubuntu-latest)": "Workspace survival shard (ubuntu-latest, ",
}
_ROLLUP_VERIFICATION_STEP_NAMES = frozenset({"Verify shard roll-up", "Run unit tests"})
_CHECKOUT_STEP_PREFIX = "Checkout repository"
_JOB_TIME_LIMIT_ANNOTATION = "The job has exceeded the maximum execution time of "
_CONCLUSIONS_BESIDE_A_CANCELLED_CHECKOUT = frozenset({"", "success", "skipped", "cancelled"})
_ALWAYS_RUN_SUMMARY_STEP_NAMES = frozenset({"Write shard roll-up summary", "Upload shard roll-up summary"})
_UNFAILED_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_JUDGED_CONCLUSIONS = frozenset({"success", "failure"})
STEP_LOOKUP_TIMEOUT_SECONDS = 30.0
MAX_STEP_LOOKUPS = 5
SHORT_SHA_CHARS = 7
_RUN_ID_PATTERN = re.compile(r"/actions/runs/(\d+)")
_SHARD_LABEL_PATTERN = re.compile(r", shard (\d+) of (\d+)\)$")

DetailLookup = Callable[[dict[str, Any]], "dict[str, Any] | None"]


def parse_run_id(link: str | None) -> str | None:
    match = _RUN_ID_PATTERN.search(str(link or ""))
    return match.group(1) if match else None


def _seconds_between(started: Any, completed: Any) -> float | None:
    try:
        start = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(completed).replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(0.0, (end - start).total_seconds())


def failure_detail(name: str, job: Mapping[str, Any] | None) -> dict[str, Any]:
    steps = (job or {}).get("steps") or []
    failed = [str(s.get("name")) for s in steps if str(s.get("conclusion")).lower() == "failure"]
    # why: the summary steps run after every failure and then fail as well, so they name no cause of their own
    failed_steps = [step for step in failed if step not in _ALWAYS_RUN_SUMMARY_STEP_NAMES] or failed
    return {
        "name": name,
        "failed_steps": failed_steps,
        "duration_seconds": _seconds_between((job or {}).get("startedAt"), (job or {}).get("completedAt")),
        "timing_gate": bool(failed_steps)
        and all(s.startswith(TIMING_GATE_STEP_PREFIX) or s in TIMING_GATE_STEP_NAMES for s in failed_steps),
    }


def _was_cancelled_during_checkout(job: Mapping[str, Any]) -> bool:
    steps = [(str(s.get("name")), str(s.get("conclusion") or "").lower()) for s in job.get("steps") or []]
    checkouts = [ended for name, ended in steps if name.startswith(_CHECKOUT_STEP_PREFIX) and ended != "skipped"]
    return (
        str(job.get("conclusion")).lower() == "cancelled"
        and checkouts[-1:] == ["cancelled"]
        and {ended for _, ended in steps} <= _CONCLUSIONS_BESIDE_A_CANCELLED_CHECKOUT
    )


def _is_shard_of(rollup_name: str, job_name: str) -> bool:
    prefix = _ROLLUP_SHARD_PREFIXES.get(rollup_name)
    if prefix is None:
        return False
    # why: a job cancelled while it waits for the gate job keeps the unfilled matrix expressions in its name
    unexpanded = f"{prefix.partition('(')[0]}(${{{{"
    return job_name.startswith((prefix, unexpanded))


def _shards_by_conclusion(rollup_name: str, jobs: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    shards: dict[str, list[Mapping[str, Any]]] = {}
    for job in jobs:
        if _is_shard_of(rollup_name, str(job.get("name") or "")):
            shards.setdefault(str(job.get("conclusion") or "").lower(), []).append(job)
    return shards


def _red_shard_jobs(rollup_name: str, jobs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    shards = _shards_by_conclusion(rollup_name, jobs)
    return [
        job for conclusion in shards if conclusion not in {"", *_UNFAILED_CONCLUSIONS} for job in shards[conclusion]
    ]


def _is_whole_judged_matrix(shards: Mapping[str, Sequence[Mapping[str, Any]]]) -> bool:
    shard_jobs = [job for same_conclusion in shards.values() for job in same_conclusion]
    labels = [_SHARD_LABEL_PATTERN.search(str(job.get("name") or "")) for job in shard_jobs]
    numbered = [(int(label[1]), int(label[2])) for label in labels if label is not None]
    whole_matrix = [(number, len(shard_jobs)) for number in range(1, len(shard_jobs) + 1)]
    return shards.keys() <= _JUDGED_CONCLUSIONS and sorted(numbered) == whole_matrix


def _job_failure_detail(name: str, jobs: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    rollup = next((job for job in jobs if job.get("name") == name), None)
    red_shards = _red_shard_jobs(name, jobs)
    if not red_shards:
        return failure_detail(name, rollup) if rollup is not None else None
    shards = _shards_by_conclusion(name, jobs)
    details = [failure_detail(name, shard) for shard in shards.get("failure") or red_shards]
    durations = [detail["duration_seconds"] for detail in details if detail["duration_seconds"] is not None]
    # why: fail safe: an unjudged shard, or a roll-up that broke by itself, needs more than a timing rerun
    allows_timing_rerun = (
        _is_whole_judged_matrix(shards)
        and set(failure_detail(name, rollup)["failed_steps"]) <= _ROLLUP_VERIFICATION_STEP_NAMES
    )
    return {
        "name": name,
        "failed_steps": list(dict.fromkeys(step for detail in details for step in detail["failed_steps"])),
        "duration_seconds": max(durations, default=None),
        "timing_gate": allows_timing_rerun and all(detail["timing_gate"] for detail in details),
    }


def gh_detail_lookup(
    repo_dir: str, proxy_env: Mapping[str, str], run: Callable[..., Any] = subprocess.run
) -> DetailLookup:
    env = {**os.environ, **proxy_env, "DOCKER_CLI_HINTS": "false"}

    def gh_json(*args: str) -> Any:
        proc = GitHubRateLimitWait(run)(
            ["gh", *args],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
            timeout=STEP_LOOKUP_TIMEOUT_SECONDS,
            env=env,
        )
        return json.loads(proc.stdout) if proc.returncode == 0 else None

    def reached_job_time_limit(job: Mapping[str, Any]) -> bool:
        path = f"repos/{{owner}}/{{repo}}/check-runs/{job.get('databaseId')}/annotations"
        try:
            annotations = gh_json("api", path) or []
            messages = [str(annotation.get("message")) for annotation in annotations]
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError, TypeError) as exc:
            logger.warning("Annotation lookup for job %s failed (%s)", job.get("databaseId"), type(exc).__name__)
            return False
        return any(message.startswith(_JOB_TIME_LIMIT_ANNOTATION) for message in messages)

    def lookup(check: dict[str, Any]) -> dict[str, Any] | None:
        run_id = parse_run_id(check.get("link"))
        if run_id is None:
            return None
        try:
            viewed = gh_json("run", "view", run_id, "--json", "jobs")
            if viewed is None:
                return None
            name, jobs = str(check.get("name")), viewed.get("jobs") or []
            detail = _job_failure_detail(name, jobs)
            named_jobs = [job for job in jobs if job.get("name") == name]
            # why: the detail of a roll-up with red shards describes those shards, which may have really failed
            if len(named_jobs) != 1 or _red_shard_jobs(name, jobs) or not _was_cancelled_during_checkout(named_jobs[0]):
                return detail
            return {**(detail or {}), "checkout_time_limit": reached_job_time_limit(named_jobs[0])}
        # why: the detail only annotates a failure and never decides one, so every lookup error yields None
        except Exception as exc:
            logger.warning("CI failure detail lookup for run %s failed (%s)", run_id, type(exc).__name__)
            return None

    return lookup


def describe_failure(detail: Mapping[str, Any]) -> str:
    name = str(detail.get("name"))
    if not detail.get("timing_gate"):
        return name
    seconds = detail.get("duration_seconds")
    took = f", {float(seconds) / 60:.1f} min" if isinstance(seconds, int | float) else ""
    return f"{name} (CI Timing Gate{took})"


def short_sha(sha: str | None) -> str:
    return (sha or "")[:SHORT_SHA_CHARS] or "unknown"
