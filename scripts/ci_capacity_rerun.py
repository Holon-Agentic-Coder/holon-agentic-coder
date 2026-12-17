# why: standard library only and Python 3.9 syntax, so the rerun runs on the runner's own python3.
from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

try:
    from scripts.ci_bookkeeping_api import GateClient, Opener, load_event
    from scripts.ci_timing_gate import API_ROOT, build_request, default_opener
except ImportError:  # why: running as a script file puts only scripts/ on sys.path
    from ci_bookkeeping_api import GateClient, Opener, load_event
    from ci_timing_gate import API_ROOT, build_request, default_opener

MAIN_BRANCH = "main"
CAPACITY_RERUN_RULE = "capacity-rerun-macos-capacity-cancel"
NOT_MAIN_PUSH_RULE = "capacity-rerun-not-main-push"
ALREADY_RERUN_RULE = "capacity-rerun-already-rerun"
NOTHING_FAILED_RULE = "capacity-rerun-nothing-failed"
OTHER_FAILURE_RULE = "capacity-rerun-other-failure"
GREEN_CONCLUSIONS = ("success", "skipped")


@dataclass(frozen=True)
class RerunDecision:
    rerun: bool
    rule: str
    detail: str


def _shows_nothing(value: object) -> bool:
    return value is None or value == "" or value == []


def _labels_of(job: Mapping[str, object]) -> list[object]:
    labels = job.get("labels")
    return labels if isinstance(labels, list) else []


def is_macos_capacity_cancel(job: Mapping[str, object]) -> bool:
    if job.get("conclusion") != "cancelled":
        return False
    labels = [label for label in _labels_of(job) if isinstance(label, str) and label.lower().startswith("macos")]
    # why: a cancel without a runner name and without a step is the hosted pool dropping the job before it started.
    return bool(labels) and _shows_nothing(job.get("runner_name")) and _shows_nothing(job.get("steps"))


def _job_names(jobs: Sequence[Mapping[str, object]]) -> str:
    return ", ".join(str(job.get("name") or "unnamed job") for job in jobs)


def _is_green(job: Mapping[str, object]) -> bool:
    return job.get("conclusion") in GREEN_CONCLUSIONS


def _run_fact_decision(run: Mapping[str, object]) -> RerunDecision | None:
    if run.get("event") != "push" or run.get("head_branch") != MAIN_BRANCH:
        event = run.get("event") or "unknown event"
        return RerunDecision(False, NOT_MAIN_PUSH_RULE, f"{event} on {run.get('head_branch') or 'no branch'}")
    # why: a rerun always arrives as attempt 2 of the same run, so any other attempt was already rerun once.
    if run.get("run_attempt") != 1:
        return RerunDecision(False, ALREADY_RERUN_RULE, f"run attempt {run.get('run_attempt')}")
    return None


def decide_rerun(run: Mapping[str, object], jobs: Sequence[Mapping[str, object]]) -> RerunDecision:
    blocked = _run_fact_decision(run)
    if blocked is not None:
        return blocked
    unsuccessful = [job for job in jobs if not _is_green(job)]
    if not unsuccessful:
        return RerunDecision(False, NOTHING_FAILED_RULE, "every job passed or was skipped")
    # why: a rerun of failed jobs also reruns a real failure beside the capacity cancel, so main would stay red anyway.
    blocked_by = [job for job in unsuccessful if not is_macos_capacity_cancel(job)]
    if blocked_by:
        return RerunDecision(False, OTHER_FAILURE_RULE, _job_names(blocked_by))
    return RerunDecision(True, CAPACITY_RERUN_RULE, _job_names(unsuccessful))


def run_jobs(client: GateClient, run_id: int) -> list[dict[str, object]]:
    jobs = client.get_json(f"actions/runs/{run_id}/jobs").get("jobs")
    if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
        raise ValueError("the jobs answer has no job list")
    return jobs


def request_rerun(client: GateClient, run_id: int) -> bytes:
    url = f"{API_ROOT}/repos/{client.repo}/actions/runs/{run_id}/rerun-failed-jobs"
    request = build_request(url, client.token)
    request.method = "POST"
    return client.opener(request)


def workflow_run_of(payload: Mapping[str, object]) -> dict[str, object] | None:
    run = payload.get("workflow_run")
    return run if isinstance(run, dict) else None


def handle(payload: Mapping[str, object], repo: str, token: str, opener: Opener = default_opener) -> RerunDecision:
    client = GateClient(repo, token, opener)
    run = workflow_run_of(payload)
    if run is None:
        return RerunDecision(False, NOT_MAIN_PUSH_RULE, "the event names no workflow_run")
    run_id = int(run["id"])
    decision = decide_rerun(run, run_jobs(client, run_id))
    if decision.rerun:
        request_rerun(client, run_id)
    return decision


def main() -> int:
    payload = load_event(os.environ.get("GITHUB_EVENT_PATH", ""))
    decision = handle(
        payload,
        os.environ.get("GITHUB_REPOSITORY", ""),
        os.environ.get("GITHUB_TOKEN", ""),
        default_opener,
    )
    outcome = "rerun requested" if decision.rerun else "no rerun"
    print(f"capacity rerun: {decision.rule}: {outcome} ({decision.detail})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
