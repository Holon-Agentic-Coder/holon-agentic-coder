from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from typing import Any

from sandbox_executor.base_ci_capacity import CapacityRerun
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.ci_failure_detail import (
    STEP_LOOKUP_TIMEOUT_SECONDS,
    _red_shard_jobs,
    parse_run_id,
)
from sandbox_executor.flow.github.ci_shard_fold import _fold_shard_checks
from sandbox_executor.github_token import GhCli

logger = logging.getLogger(__name__)

PASSED = "passed"
PENDING = "pending"
CANCELLED = "cancelled"
FAILED = "failed"

PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
CANCELLED_CONCLUSIONS = frozenset({"cancelled", "stale"})
PENDING_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
CHECK_RUNS_JQ = ".check_runs[] | {id, name, status, conclusion, head_sha, details_url, check_suite_id: .check_suite.id}"
CHECK_SUITES_JQ = ".check_suites[] | {id, status}"

_COMPLETED_STATUS = "completed"
_NON_FAILING_CONCLUSIONS = PASSING_CONCLUSIONS | CANCELLED_CONCLUSIONS
_STARTUP_FAILURE = "startup_failure"
_WORKFLOW_RUNS_JQ = ".workflow_runs[] | {id, name, event, status, conclusion, html_url}"
_SCHEDULE_EVENT = "schedule"
_STEP_RAN_CONCLUSIONS = frozenset({"success", "failure"})
_SUCCESS_CONCLUSION = "success"
_UNIT_JOB_PREFIX = "unit (ubuntu"
_UNIT_TEST_STEP = "Run unit tests"

HeadCheck = dict[str, Any]
_WorkflowRun = dict[str, str]
HeadChecksProbe = Callable[[str], "list[HeadCheck] | None"]
RunRerunner = Callable[[str], bool]


# why: the review guards import this runner under its historical name and their tests patch it there
_run_gh = GhCli(STEP_LOOKUP_TIMEOUT_SECONDS)


def _as_check(raw: Mapping[str, Any]) -> HeadCheck:
    return {
        "check_run_id": int(raw.get("id") or 0),
        "name": str(raw.get("name") or ""),
        "status": str(raw.get("status") or "").lower(),
        "conclusion": str(raw.get("conclusion") or "").lower(),
        "head_sha": str(raw.get("head_sha") or ""),
        "check_suite_id": int(raw.get("check_suite_id") or 0),
        "run_id": parse_run_id(raw.get("details_url")),
    }


def parse_check_runs(output: str) -> list[HeadCheck]:
    return [_as_check(json.loads(line)) for line in output.splitlines() if line.strip()]


def latest_checks_for_head(checks: list[HeadCheck], sha: str) -> list[HeadCheck]:
    newest_by_suite_and_name: dict[tuple[int, str], HeadCheck] = {}
    for check in checks:
        if check.get("head_sha") != sha:
            continue
        suite_and_name_key = (int(check.get("check_suite_id") or 0), str(check.get("name") or ""))
        if suite_and_name_key not in newest_by_suite_and_name or int(check.get("check_run_id") or 0) > int(
            newest_by_suite_and_name[suite_and_name_key].get("check_run_id") or 0
        ):
            newest_by_suite_and_name[suite_and_name_key] = check
    return sorted(
        _fold_shard_checks(list(newest_by_suite_and_name.values())),
        key=lambda check: (str(check.get("name")), int(check.get("check_suite_id") or 0)),
    )


def parse_suite_statuses(output: str) -> dict[int, str]:
    suites = [json.loads(line) for line in output.splitlines() if line.strip()]
    return {int(suite.get("id") or 0): str(suite.get("status") or "").lower() for suite in suites}


def with_suite_status(checks: list[HeadCheck], statuses: Mapping[int, str]) -> list[HeadCheck]:
    return [{**check, "suite_status": statuses.get(int(check.get("check_suite_id") or 0), "")} for check in checks]


def _parse_workflow_runs(output: str) -> list[_WorkflowRun]:
    runs: list[_WorkflowRun] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        raw = json.loads(line)
        if not isinstance(raw, Mapping):
            raise TypeError("workflow run entry must be a mapping")
        raw_id = raw.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
            continue
        run_id = str(raw_id).strip()
        if not run_id:
            continue
        runs.append(
            {
                "run_id": run_id,
                "name": str(raw.get("name") or "").strip(),
                "event": str(raw.get("event") or "").lower(),
                "status": str(raw.get("status") or "").lower(),
                "conclusion": str(raw.get("conclusion") or "").lower(),
                "html_url": str(raw.get("html_url") or "").strip(),
            }
        )
    return runs


def _startup_failure_runs(runs: list[_WorkflowRun]) -> list[_WorkflowRun]:
    failed = [run for run in runs if run.get("event") != _SCHEDULE_EVENT and run.get("conclusion") == _STARTUP_FAILURE]
    return sorted(failed, key=lambda run: (run["name"], run["run_id"]))


def _fetch_workflow_runs(
    repo_dir: str,
    sha: str,
    proxy_env: Mapping[str, str] | None,
) -> list[_WorkflowRun] | None:
    argv = [
        "gh",
        "api",
        "--paginate",
        f"repos/{{owner}}/{{repo}}/actions/runs?head_sha={sha}",
        "--jq",
        _WORKFLOW_RUNS_JQ,
    ]
    output = _run_gh.stdout(argv, repo_dir, proxy_env)
    if output is None:
        return None
    try:
        return _parse_workflow_runs(output)
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        return None


def _startup_failure_head_checks(runs: list[_WorkflowRun] | None, sha: str) -> list[HeadCheck]:
    if not runs:
        return []
    return [
        {
            "check_run_id": 0,
            "name": run["name"] or f"workflow-run-{run['run_id']}",
            "status": _COMPLETED_STATUS,
            "conclusion": _STARTUP_FAILURE,
            "head_sha": sha,
            "check_suite_id": 0,
            "suite_status": _COMPLETED_STATUS,
            "run_id": run["run_id"],
        }
        for run in _startup_failure_runs(runs)
    ]


def _exclude_schedule_checks(
    checks: list[HeadCheck],
    run_events: Mapping[str, str] | None,
) -> list[HeadCheck]:
    if not run_events:
        return checks
    non_schedule = [
        check
        for check in checks
        if check.get("run_id") is None or run_events.get(str(check.get("run_id"))) != _SCHEDULE_EVENT
    ]
    return non_schedule or checks


def _with_run_events(checks: list[HeadCheck], run_events: Mapping[str, str] | None) -> list[HeadCheck]:
    known_events = run_events or {}
    return [{**check, "event": known_events.get(str(check.get("run_id")), "")} for check in checks]


def probe_head_checks(repo_dir: str, sha: str, proxy_env: Mapping[str, str] | None = None) -> list[HeadCheck] | None:
    commit_api_base = f"repos/{{owner}}/{{repo}}/commits/{sha}"
    check_runs_argv = ["gh", "api", "--paginate", f"{commit_api_base}/check-runs", "--jq", CHECK_RUNS_JQ]
    check_suites_argv = ["gh", "api", "--paginate", f"{commit_api_base}/check-suites", "--jq", CHECK_SUITES_JQ]
    try:
        runs_out = _run_gh.stdout(check_runs_argv, repo_dir, proxy_env)
        if runs_out is None:
            return None
        suites_out = _run_gh.stdout(check_suites_argv, repo_dir, proxy_env)
        if suites_out is None:
            return None
        checks = with_suite_status(
            latest_checks_for_head(parse_check_runs(runs_out), sha),
            parse_suite_statuses(suites_out),
        )
    except Exception as exc:
        logger.warning("Head check probe for %s failed (%s)", sha, type(exc).__name__)
        return None
    if not checks:
        return _startup_failure_head_checks(_fetch_workflow_runs(repo_dir, sha, proxy_env), sha)
    # why: skip actions/runs when no check has a run_id so non-Actions checks and legacy mocks stay untouched
    if any(check.get("run_id") is not None for check in checks):
        workflow_runs = _fetch_workflow_runs(repo_dir, sha, proxy_env)
        run_events = {run["run_id"]: run["event"] for run in workflow_runs} if workflow_runs is not None else None
        return _with_run_events(_exclude_schedule_checks(checks, run_events), run_events)
    return checks


def gh_head_checks_probe(repo_dir: str, proxy_env: Mapping[str, str] | None = None) -> HeadChecksProbe:
    return lambda sha: probe_head_checks(repo_dir, sha, proxy_env)


def _fetch_run_jobs(repo_dir: str, run_id: str, proxy_env: Mapping[str, str] | None) -> list[Any] | None:
    output = _run_gh.stdout(["gh", "run", "view", run_id, "--json", "jobs"], repo_dir, proxy_env)
    if output is None:
        return None
    try:
        jobs = json.loads(output).get("jobs")
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        return None
    return jobs if isinstance(jobs, list) else None


def _no_step_ran_in_job(jobs: list[Any], job_name: str) -> bool:
    try:
        named_jobs = _red_shard_jobs(job_name, jobs) or [job for job in jobs if job.get("name") == job_name]
        step_conclusions = {
            str(step.get("conclusion") or "").lower() for job in named_jobs for step in job.get("steps") or []
        }
    except (TypeError, AttributeError):
        return False
    return bool(named_jobs) and _STEP_RAN_CONCLUSIONS.isdisjoint(step_conclusions)


def _step_succeeded(jobs: list[Any], job_name: str, step_name: str) -> bool:
    try:
        conclusions = [
            str(step.get("conclusion") or "").lower()
            for job in jobs
            if job.get("name") == job_name
            for step in job.get("steps") or []
            if step.get("name") == step_name
        ]
    except (TypeError, AttributeError):
        return False
    return bool(conclusions) and all(conclusion == _SUCCESS_CONCLUSION for conclusion in conclusions)


def _ran_unit_tests(repo_dir: str, check: Mapping[str, Any], proxy_env: Mapping[str, str] | None) -> bool:
    run_id = str(check.get("run_id") or "")
    if not run_id or check.get("conclusion") != _SUCCESS_CONCLUSION:
        return False
    jobs = _fetch_run_jobs(repo_dir, run_id, proxy_env)
    return jobs is not None and _step_succeeded(jobs, str(check.get("name") or ""), _UNIT_TEST_STEP)


def green_head_ran_unit_tests(repo_dir: str, sha: str, proxy_env: Mapping[str, str] | None = None) -> bool:
    checks = probe_head_checks(repo_dir, sha, proxy_env)
    if checks is None or classify_head_checks(checks) != PASSED:
        return False
    unit_checks = [check for check in checks if str(check.get("name") or "").startswith(_UNIT_JOB_PREFIX)]
    return bool(unit_checks) and all(_ran_unit_tests(repo_dir, check, proxy_env) for check in unit_checks)


def capacity_rerun(repo_dir: str, proxy_env: Mapping[str, str] | None = None) -> CapacityRerun:
    def no_step_ran(check: Mapping[str, Any]) -> bool:
        run_id = str(check.get("run_id") or "")
        jobs = _fetch_run_jobs(repo_dir, run_id, proxy_env) if run_id else None
        return jobs is not None and _no_step_ran_in_job(jobs, str(check.get("name") or ""))

    adapter = GitHubAdapter(repo_dir, dict(proxy_env) if proxy_env else None)
    return CapacityRerun(no_step_ran=no_step_ran, rerun=adapter.rerun_run)


def is_pending(check: Mapping[str, Any]) -> bool:
    return check.get("status") != _COMPLETED_STATUS


def suite_pending(check: Mapping[str, Any]) -> bool:
    return "suite_status" in check and check.get("suite_status") != _COMPLETED_STATUS


def is_cancelled(check: Mapping[str, Any]) -> bool:
    return not is_pending(check) and check.get("conclusion") in CANCELLED_CONCLUSIONS


def is_failed(check: Mapping[str, Any]) -> bool:
    return not is_pending(check) and check.get("conclusion") not in _NON_FAILING_CONCLUSIONS


def classify_head_checks(checks: list[HeadCheck]) -> str:
    if any(is_failed(check) for check in checks):
        return FAILED
    if not checks or any(is_pending(check) or suite_pending(check) for check in checks):
        return PENDING
    if any(is_cancelled(check) for check in checks):
        return CANCELLED
    return PASSED
