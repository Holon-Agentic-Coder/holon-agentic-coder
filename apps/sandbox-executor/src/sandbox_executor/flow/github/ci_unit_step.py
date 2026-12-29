from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import parse_gh_json
from sandbox_executor.flow.github.ci_failure_detail import parse_run_id
from sandbox_executor.flow.github.ci_final_head_rerun import BOOKKEEPING_PATH_PREFIXES
from sandbox_executor.flow.github.ci_head_checks import (
    CHECK_RUNS_JQ,
    latest_checks_for_head,
    parse_check_runs,
)
from sandbox_executor.flow.github.ci_policy import _is_passed, _is_skipped
from sandbox_executor.flow.recut_guard import has_parent_intent
from sandbox_executor.git import run_git
from sandbox_executor.git_flow import normalise_base_branch
from sandbox_executor.plan_paths import PLAN_SEGMENT, bare_branch

_UNIT_JOB_NAME = "unit (ubuntu-latest)"
_UNIT_STEP_NAME = "Run unit tests"
_MAX_BOOKKEEPING_ANCESTORS = 20
_UNIT_STEP_UNMEASURED_KEY = "unit_step_unmeasured"


_UNIT_JOB_NAME_PREFIX = "unit"
_INTENT_SEGMENT_PREFIX = "I-"
_CHILD_WITHOUT_UNIT_JOB_NOTE = (
    "[CI] This child flow has no unit test evidence from CI: no unit job ran on its head. "
    "The pull request of the parent into main must supply the unit test evidence."
)


@dataclass(frozen=True)
class _UnitJobRule:
    required: bool = False
    child_of_plan_branch: bool = False
    log: Callable[[str], None] | None = None


@dataclass(frozen=True)
class _UnitJobWait:
    probe: Callable[[], dict[str, Any] | None]
    clock: Callable[[], float]
    sleep: Callable[[float], None]
    timeout_seconds: float
    poll_seconds: float


def _targets_plan_branch(target_branch: Any) -> bool:
    segments = bare_branch(normalise_base_branch(str(target_branch or ""))).split("/")
    if len(segments) < 2 or not segments[0].startswith(_INTENT_SEGMENT_PREFIX):
        return False
    return PLAN_SEGMENT.match(segments[-1]) is not None


def _unit_job_rule(context: FlowContext) -> _UnitJobRule:
    targeted = context.targeted_execute_tests or context.targeted_review_tests
    intent = context.intent_data
    child = has_parent_intent(intent) and _targets_plan_branch(intent.get("target_branch"))
    return _UnitJobRule(required=bool(targeted), child_of_plan_branch=child, log=context.log)


def _lists_unit_check(ci_status: Mapping[str, Any]) -> bool:
    checks = ci_status.get("checks") or []
    names = (str(check.get("name") or "").strip().lower() for check in checks if isinstance(check, dict))
    return any(name.startswith(_UNIT_JOB_NAME_PREFIX) for name in names)


def _child_head_lacks_unit_job(rule: _UnitJobRule, ci_status: Mapping[str, Any]) -> bool:
    if not (rule.required and rule.child_of_plan_branch) or ci_status.get("source") != "github_cli":
        return False
    checks = ci_status.get("checks")
    return isinstance(checks, list) and bool(checks) and not _lists_unit_check(ci_status)


def _unit_check_registered_within(wait: _UnitJobWait) -> dict[str, Any] | None:
    deadline = wait.clock() + wait.timeout_seconds
    while (remaining := deadline - wait.clock()) > 0:
        wait.sleep(max(0.0, min(wait.poll_seconds, remaining)))
        fresh = wait.probe()
        if fresh is not None and _lists_unit_check(fresh):
            return fresh
    return None


def _await_child_unit_job(
    rule: _UnitJobRule, ci_status: dict[str, Any], wait: _UnitJobWait
) -> tuple[dict[str, Any], bool]:
    if not _child_head_lacks_unit_job(rule, ci_status):
        return ci_status, False
    registered = _unit_check_registered_within(wait)
    if registered is not None:
        return registered, False
    fresh = wait.probe()
    if fresh is None or fresh.get("source") != "github_cli":
        return ci_status, False
    if not _child_head_lacks_unit_job(rule, fresh):
        return fresh, False
    if rule.log is not None:
        rule.log(_CHILD_WITHOUT_UNIT_JOB_NOTE)
    return fresh, True


def _unit_job_required_after_wait(rule: _UnitJobRule, ci_status: Mapping[str, Any], exempt: bool) -> bool:
    if not rule.required:
        return False
    # why: a unit job that registers after the wait, while other checks settle, ends the exemption
    return not exempt or _lists_unit_check(ci_status)


def _unit_check_in(ci_status: Mapping[str, Any]) -> dict[str, Any] | None:
    checks = ci_status.get("checks") or []
    for check in checks:
        if isinstance(check, dict) and str(check.get("name") or "").strip() == _UNIT_JOB_NAME:
            return check
    return None


def _gh_view(github: Any, argv: list[str], repo_dir: str) -> Any:
    if github is None or not hasattr(github, "gh"):
        return None
    try:
        return github.gh(argv, repo_dir)
    except TypeError:
        try:
            return github.gh(argv)
        except (OSError, subprocess.SubprocessError):
            return None
    except (OSError, subprocess.SubprocessError):
        return None


def _unit_step_passed_in_jobs(jobs: list[Any]) -> bool | None:
    for job in jobs:
        if not isinstance(job, dict) or str(job.get("name") or "").strip() != _UNIT_JOB_NAME:
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            return None
        for step in steps:
            if isinstance(step, dict) and str(step.get("name") or "").strip() == _UNIT_STEP_NAME:
                return str(step.get("conclusion") or "").lower() == "success"
        return False
    return False


def _job_unit_step_passed(github: Any, run_id: str, repo_dir: str) -> bool | None:
    proc = _gh_view(github, ["run", "view", run_id, "--json", "jobs"], repo_dir)
    if proc is None or getattr(proc, "returncode", 1) != 0:
        return None
    data = parse_gh_json(getattr(proc, "stdout", ""))
    jobs = data.get("jobs") if isinstance(data, dict) else None
    return _unit_step_passed_in_jobs(jobs) if isinstance(jobs, list) else None


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _check_run_links(stdout: str) -> dict[int, str]:
    links: dict[int, str] = {}
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(raw, dict) and (raw_id := _safe_int(raw.get("id"))) is not None:
            links[raw_id] = str(raw.get("details_url") or "")
    return links


def _commit_unit_run_id(github: Any, sha: str, repo_dir: str) -> str | None:
    argv = ["api", "--paginate", f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs", "--jq", CHECK_RUNS_JQ]
    proc = _gh_view(github, argv, repo_dir)
    if proc is None or getattr(proc, "returncode", 1) != 0:
        return None
    stdout = str(getattr(proc, "stdout", "") or "")
    try:
        checks = latest_checks_for_head(parse_check_runs(stdout), sha)
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        return None
    links = _check_run_links(stdout)
    for check in checks:
        if not isinstance(check, dict):
            continue
        conclusion = str(check.get("conclusion") or "").strip().lower()
        if str(check.get("name") or "").strip() == _UNIT_JOB_NAME and conclusion == "success":
            check_id = _safe_int(check.get("check_run_id"))
            return parse_run_id(links.get(check_id, "")) if check_id is not None else None
    return None


def _resolve_head_sha(repo_dir: str, head_sha: str | None) -> str:
    if head_sha and head_sha.strip():
        return head_sha.strip()
    try:
        proc = run_git(["rev-parse", "HEAD"], cwd=repo_dir, check=False)
    except OSError:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _earlier_head_unit_step_passed(repo_dir: str, head_sha: str, github: Any) -> bool:
    if not head_sha:
        return False
    rev_list = run_git(
        ["rev-list", "--first-parent", f"--max-count={_MAX_BOOKKEEPING_ANCESTORS + 1}", head_sha],
        cwd=repo_dir,
        check=False,
    )
    if rev_list.returncode != 0:
        return False
    ancestors = [line.strip() for line in rev_list.stdout.splitlines() if line.strip()][1:]
    for ancestor in ancestors:
        diff = run_git(
            ["diff", "--name-only", "--no-renames", f"{ancestor}..{head_sha}", "--"], cwd=repo_dir, check=False
        )
        if diff.returncode != 0:
            return False
        changed = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
        if any(not path.startswith(BOOKKEEPING_PATH_PREFIXES) for path in changed):
            return False
        run_id = _commit_unit_run_id(github, ancestor, repo_dir)
        if run_id and _job_unit_step_passed(github, run_id, repo_dir) is True:
            return True
    return False


def _mark_unmeasured(ci_status: dict[str, Any], reason: str) -> tuple[bool, str]:
    ci_status["measured"] = False
    ci_status["all_passed"] = False
    ci_status[_UNIT_STEP_UNMEASURED_KEY] = True
    ci_status["unknown_reason"] = reason
    return False, reason


def _is_unit_check_success(unit_check: Mapping[str, Any]) -> bool:
    state = str(unit_check.get("state") or "").strip().upper()
    conclusion = str(unit_check.get("conclusion") or "").strip().lower()
    if state in ("NEUTRAL", "SKIPPED") or conclusion in ("neutral", "skipped"):
        return False
    if conclusion:
        return conclusion == "success"
    if state:
        return state == "SUCCESS"
    return _is_passed(dict(unit_check))


def _unit_check_unmeasured_reason(unit_check: dict[str, Any], repo_dir: str, resolved_head: str, github: Any) -> str:
    if _is_skipped(unit_check):
        if _earlier_head_unit_step_passed(repo_dir, resolved_head, github):
            return ""
        return f"{_UNIT_JOB_NAME} was skipped with no earlier passing unit test head; tests not measured"
    if not _is_unit_check_success(unit_check):
        return f"{_UNIT_JOB_NAME} did not pass; tests not measured"
    run_id = parse_run_id(unit_check.get("link"))
    step_passed = _job_unit_step_passed(github, run_id, repo_dir) if run_id else None
    if step_passed is True or (
        step_passed is False and _earlier_head_unit_step_passed(repo_dir, resolved_head, github)
    ):
        return ""
    if step_passed is False:
        return (
            f"{_UNIT_STEP_NAME} step in {_UNIT_JOB_NAME} was skipped with no earlier passing head; tests not measured"
        )
    return f"{_UNIT_JOB_NAME} job steps could not be read; tests not measured"


def _passed_check_count(ci_status: Mapping[str, Any]) -> int:
    raw = ci_status.get("passed")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return sum(1 for check in ci_status.get("checks") or [] if isinstance(check, dict) and _is_passed(check))


def _absent_unit_job_verdict(
    ci_status: dict[str, Any], repo_dir: str, head_sha: str | None, github: Any, unit_job_required: bool
) -> tuple[bool, str]:
    if not unit_job_required:
        return True, ""
    if _earlier_head_unit_step_passed(repo_dir, _resolve_head_sha(repo_dir, head_sha), github):
        return True, ""
    return _mark_unmeasured(ci_status, f"{_UNIT_JOB_NAME} job is absent; tests not measured")


def _verify_unit_test_step(
    ci_status: dict[str, Any],
    repo_dir: str,
    head_sha: str | None,
    github: Any,
    *,
    require_unit_job: bool = False,
) -> tuple[bool, str]:
    if ci_status.get("source") != "github_cli" or ci_status.get("failed", 0) > 0 or ci_status.get("pending", 0) > 0:
        return True, ""
    if ci_status.get("total", 0) == 0:
        lists_no_check = require_unit_job and isinstance(ci_status.get("checks"), list)
        return _absent_unit_job_verdict(ci_status, repo_dir, head_sha, github, lists_no_check)
    if _passed_check_count(ci_status) == 0:
        return _mark_unmeasured(ci_status, "all CI checks were skipped; tests not measured")
    unit_check = _unit_check_in(ci_status)
    if unit_check is None:
        # why: synthetic test dicts without "checks" carry no check list to inspect; real probe output always has it.
        inspectable = require_unit_job and "checks" in ci_status
        return _absent_unit_job_verdict(ci_status, repo_dir, head_sha, github, inspectable)
    reason = _unit_check_unmeasured_reason(unit_check, repo_dir, _resolve_head_sha(repo_dir, head_sha), github)
    return _mark_unmeasured(ci_status, reason) if reason else (True, "")
