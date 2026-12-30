from __future__ import annotations

import functools
import json
import logging
import os
import subprocess
from collections.abc import Mapping
from typing import Any

from sandbox_executor.budgets import resolve_review_ci_wait_seconds
from sandbox_executor.flow.constants import CI_REGISTRATION_POLL_SECONDS
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.ci import (
    _extract_failed_ci_check_names,
    _wait_for_ci_registration,
    resolve_ci_registration_timeout,
)
from sandbox_executor.flow.github.ci_failure_detail import (
    MAX_STEP_LOOKUPS,
    DetailLookup,
    describe_failure,
    failure_detail,
    gh_detail_lookup,
)
from sandbox_executor.flow.github.ci_final_head_rerun import BOOKKEEPING_PATH_PREFIXES as BOOKKEEPING_PATH_PREFIXES
from sandbox_executor.flow.github.ci_final_head_rerun import _bookkeeping_only as _bookkeeping_only
from sandbox_executor.flow.github.ci_final_head_rerun import _eligible_run_ids, _rerun_timing_once
from sandbox_executor.flow.github.ci_final_head_rerun import _failed_run_ids as _failed_run_ids
from sandbox_executor.flow.github.ci_final_head_rerun import _git_changed_paths as _git_changed_paths
from sandbox_executor.flow.github.ci_final_head_seams import (
    FinalHeadSeams,
    Probe,
    _failed_checks_by_name,
    _FinalHeadCheck,
    _git_gh_head,
)
from sandbox_executor.flow.github.ci_final_head_seams import _resolve_final_head as _resolve_final_head
from sandbox_executor.flow.github.ci_head_checks import (
    _WORKFLOW_RUNS_JQ,
    CANCELLED_CONCLUSIONS,
    CHECK_RUNS_JQ,
    PASSING_CONCLUSIONS,
    HeadCheck,
    _parse_workflow_runs,
    _startup_failure_runs,
    is_pending,
    latest_checks_for_head,
    parse_check_runs,
)
from sandbox_executor.flow.github.ci_policy import code_scanning_workflow_for, core_ci_registered, summarise_ci_checks
from sandbox_executor.flow.github.ci_timing_rerun import _retry_timing_noise
from sandbox_executor.flow.github.ci_unit_step import (
    _await_child_unit_job,
    _await_unit_rollup,
    _unit_job_required_after_wait,
    _unit_job_rule,
    _UnitJobWait,
    _verify_unit_test_step,
)
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy, wait_for_pending_ci
from sandbox_executor.flow.github.ci_wait_timing import _gh_timing_lookup
from sandbox_executor.knowledge import CredentialRedactor

logger = logging.getLogger(__name__)

MAX_REASON_CHARS = 300

PR_HEAD_LAGGED_REASON = "pull request head lagged the pushed head"
NO_CHECKS_REASON = "no checks registered for the pushed head"
LOOKUP_FAILED_REASON = "check-runs lookup failed for the pushed head"
_QUEUED_STATUS = "queued"
_UNREGISTERED = {"source": "unregistered", "total": 0, "pending": 0, "checks": []}


def _pr_bucket(head_check: HeadCheck) -> tuple[str, str]:
    conclusion = head_check.get("conclusion")
    if is_pending(head_check):
        return "pending", "QUEUED" if head_check.get("status") == _QUEUED_STATUS else "PENDING"
    if conclusion == "skipped":
        return "skipping", "SKIPPED"
    if conclusion in PASSING_CONCLUSIONS:
        return "pass", "SUCCESS"
    if conclusion in CANCELLED_CONCLUSIONS:
        return "cancel", "CANCELLED"
    return "fail", "FAILURE"


def _details_urls(output: str) -> dict[int, str]:
    raws = [json.loads(line) for line in output.splitlines() if line.strip()]
    return {int(raw.get("id") or 0): str(raw.get("details_url") or "") for raw in raws}


def _as_pr_check(head_check: HeadCheck, links: Mapping[int, str]) -> dict[str, Any]:
    bucket, state = _pr_bucket(head_check)
    link = links.get(int(head_check.get("check_run_id") or 0), "")
    name = str(head_check.get("name") or "")
    workflow = code_scanning_workflow_for(name)
    return {"name": name, "workflow": workflow, "bucket": bucket, "state": state, "link": link}


def _lookup_failed(detail: str) -> dict[str, Any]:
    head = CredentialRedactor.redact_text(detail.strip().splitlines()[0] if detail.strip() else "")[:200]
    return {**_UNREGISTERED, "unknown_reason": f"{LOOKUP_FAILED_REASON}: {head}".rstrip(": ")}


def _startup_failure_status(check: _FinalHeadCheck, sha: str) -> dict[str, Any] | None:
    argv = ["api", "--paginate", f"repos/{{owner}}/{{repo}}/actions/runs?head_sha={sha}", "--jq", _WORKFLOW_RUNS_JQ]
    try:
        proc = check.github.gh(argv, check.repo_dir)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        runs = _parse_workflow_runs(proc.stdout)
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        return None
    failed = _startup_failure_runs(runs)
    if not failed:
        return None
    entries = [
        {
            "name": run["name"] or f"workflow-run-{run['run_id']}",
            "workflow": run["name"],
            "bucket": "fail",
            "state": "STARTUP_FAILURE",
            "link": run["html_url"],
        }
        for run in failed
    ]
    return summarise_ci_checks(entries)


def _probe_with_startup_failure(check: _FinalHeadCheck, base_probe: Probe, pushed_sha: str | None) -> Probe:
    if check.seams.probe is not None or not pushed_sha:
        return base_probe

    def probe() -> dict[str, Any]:
        ci_status = base_probe()
        if core_ci_registered(ci_status):
            return ci_status
        return _startup_failure_status(check, pushed_sha) or ci_status

    return probe


def _commit_probe(check: _FinalHeadCheck, sha: str) -> Probe:
    argv = ["api", "--paginate", f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs", "--jq", CHECK_RUNS_JQ]

    def probe() -> dict[str, Any]:
        try:
            proc = check.github.gh(argv, check.repo_dir)
        except Exception as exc:
            logger.warning("final head check-run probe lookup failed (%s)", type(exc).__name__)
            return _lookup_failed(str(exc))
        if proc.returncode != 0:
            return _lookup_failed(proc.stderr or f"gh exited {proc.returncode}")
        checks = latest_checks_for_head(parse_check_runs(proc.stdout), sha)
        links = _details_urls(proc.stdout)
        if checks:
            return summarise_ci_checks([_as_pr_check(c, links) for c in checks])
        # why: injected seams.probe test doubles script only check-runs and must not receive actions/runs calls
        if check.seams.probe is None:
            return _startup_failure_status(check, sha) or dict(_UNREGISTERED)
        return dict(_UNREGISTERED)

    return probe


def _holding_registered_status(probe: Probe, registered_status: dict[str, Any]) -> Probe:
    latest = registered_status

    def holding_probe() -> dict[str, Any]:
        nonlocal latest
        status = probe()
        if core_ci_registered(status):
            latest = status
        return latest

    return holding_probe


def _select_probe(check: _FinalHeadCheck) -> tuple[Probe, str | None]:
    seams = check.seams
    default_pushed, default_pr = _git_gh_head(check)
    pushed = (seams.pushed_head or default_pushed)()
    pr_head = (seams.pr_head or default_pr)() if pushed else None
    if not pushed or not pr_head or pr_head == pushed:
        return seams.probe or check.default_probe(), None
    return _commit_probe(check, pushed), f"{PR_HEAD_LAGGED_REASON} ({pr_head[:8]} vs {pushed[:8]})"


def final_head_record(state: str, reason: str = "", **extra: Any) -> dict[str, Any]:
    return {"state": state, "failed_checks": [], "failed_details": [], "ci_wait": None, "reason": reason, **extra}


def _failed_details(ci_status: dict[str, Any], names: list[str], detail_lookup: DetailLookup) -> list[dict[str, Any]]:
    checks = _failed_checks_by_name(ci_status, names)
    looked_up = [detail_lookup(c) if i < MAX_STEP_LOOKUPS else None for i, c in enumerate(checks)]
    return [d or failure_detail(c["name"], None) for c, d in zip(checks, looked_up, strict=True)]


def classify_final_head(
    ci_status: dict[str, Any], wait_record: dict[str, Any] | None, detail_lookup: DetailLookup
) -> dict[str, Any]:
    names = _extract_failed_ci_check_names(ci_status) if ci_status.get("source") == "github_cli" else []
    if names:
        details = _failed_details(ci_status, names, detail_lookup)
        return final_head_record("failed", failed_checks=names, failed_details=details, ci_wait=wait_record)
    if not core_ci_registered(ci_status):
        reason = ci_status.get("unknown_reason") or "CI checks were not measured on GitHub."
        return final_head_record("unknown", reason, ci_wait=wait_record)
    if ci_status.get("pending", 0) > 0:
        pending = ", ".join((wait_record or {}).get("pending_checks") or [])
        reason = f"CI checks were still pending when the wait budget ran out: {pending}".rstrip(": ")
        return final_head_record("unknown", reason, ci_wait=wait_record)
    if ci_status.get("measured") is False:
        reason = ci_status.get("unknown_reason") or "CI unit test step was not measured."
        return final_head_record("unknown", reason, ci_wait=wait_record)
    if ci_status.get("all_passed") is True:
        return final_head_record("success", ci_wait=wait_record)
    reason = ci_status.get("unknown_reason") or "CI reported no checks."
    return final_head_record("unknown", reason, ci_wait=wait_record)


def _branch_status(check: _FinalHeadCheck, probe: Probe, policy: CiWaitPolicy) -> dict[str, Any]:
    seams = check.seams
    pushed_sha = (seams.pushed_head or _git_gh_head(check)[0])() if seams.probe is None else None
    effective_probe = _probe_with_startup_failure(check, probe, pushed_sha)
    wait_probe = _probe_with_startup_failure(check, check.default_probe(), pushed_sha)
    ci_status = effective_probe()
    if core_ci_registered(ci_status):
        return ci_status
    _wait_for_ci_registration(
        check.context,
        check.repo_dir,
        check.branch,
        dict(seams.proxy_env),
        resolve_ci_registration_timeout(seams.registration_timeout),
        CI_REGISTRATION_POLL_SECONDS,
        policy.clock,
        policy.sleep,
        probe=wait_probe,
    )
    ci_status = effective_probe()
    return ci_status if core_ci_registered(ci_status) else {**ci_status, "unknown_reason": NO_CHECKS_REASON}


def _lagged_status(check: _FinalHeadCheck, probe: Probe, policy: CiWaitPolicy) -> tuple[Probe, dict[str, Any]]:
    ci_status = probe()
    if core_ci_registered(ci_status):
        return probe, ci_status
    policy.sleep(CI_REGISTRATION_POLL_SECONDS)
    probe, still_lagged = _select_probe(check)
    if still_lagged is None:
        return probe, _branch_status(check, probe, policy)
    ci_status = probe()
    if core_ci_registered(ci_status):
        return probe, ci_status
    cause = ci_status.get("unknown_reason") or NO_CHECKS_REASON
    return probe, {**ci_status, "unknown_reason": f"{still_lagged}; {cause}"}


def _default_policy(check: _FinalHeadCheck) -> CiWaitPolicy:
    check_timing = _gh_timing_lookup(check.repo_dir, check.seams.proxy_env) if check.seams.probe is None else None
    budget = resolve_review_ci_wait_seconds(os.environ)
    return CiWaitPolicy(budget, check_timing=check_timing, queued_allowance_seconds=budget)


def _pending_settled(
    check: _FinalHeadCheck, probe: Probe, ci_status: dict[str, Any], policy: CiWaitPolicy
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if not core_ci_registered(ci_status) or ci_status.get("pending", 0) <= 0:
        return ci_status, None
    ci_status, waited = wait_for_pending_ci(
        check.context, _holding_registered_status(probe, ci_status), ci_status, policy, stop_on_failure=True
    )
    return ci_status, waited.as_record()


def _settled_status(check: _FinalHeadCheck) -> tuple[dict[str, Any], dict[str, Any] | None, bool]:
    policy = check.seams.policy or _default_policy(check)
    probe, lagged = _select_probe(check)
    if lagged is None:
        ci_status = _branch_status(check, probe, policy)
    else:
        probe, ci_status = _lagged_status(check, probe, policy)
    timeout = resolve_ci_registration_timeout(check.seams.registration_timeout)
    unit_job_wait = _UnitJobWait(probe, policy.clock, policy.sleep, timeout, CI_REGISTRATION_POLL_SECONDS)
    rule = _unit_job_rule(check.context)
    ci_status, exempt = _await_child_unit_job(rule, ci_status, unit_job_wait)
    settled, wait_record = _pending_settled(check, probe, ci_status, policy)
    with_rollup = _await_unit_rollup(rule, settled, unit_job_wait)
    if with_rollup is settled:
        return settled, wait_record, exempt
    settled, rollup_record = _pending_settled(check, probe, with_rollup, policy)
    return settled, rollup_record or wait_record, exempt


def _classify_settled(check: _FinalHeadCheck) -> tuple[dict[str, Any], dict[str, Any]]:
    ci_status, wait_record, exempt = _settled_status(check)
    if ci_status.get("source") == "github_cli" and ci_status.get("failed", 0) == 0 and ci_status.get("pending", 0) == 0:
        head_sha = (check.seams.pushed_head or _git_gh_head(check)[0])() if check.seams.probe is None else None
        required = _unit_job_required_after_wait(_unit_job_rule(check.context), ci_status, exempt)
        _verify_unit_test_step(ci_status, check.repo_dir, head_sha, check.github, require_unit_job=required)
    lookup = check.seams.detail_lookup or gh_detail_lookup(check.repo_dir, check.seams.proxy_env)
    return classify_final_head(ci_status, wait_record, lookup), ci_status


def check_final_head_ci(
    context: FlowContext, repo_dir: str, branch: str, seams: FinalHeadSeams | None = None
) -> dict[str, Any]:
    if context.dry_run or context.skip_push:
        return final_head_record("skipped", "dry run" if context.dry_run else "push skipped")
    seams = seams or FinalHeadSeams()
    github = seams.github or GitHubAdapter(repo_dir, dict(seams.proxy_env))
    check = _FinalHeadCheck(context, repo_dir, branch, seams, github)
    try:
        record, ci_status = _classify_settled(check)
        if record["state"] != "failed":
            return record
        eligible = functools.partial(_eligible_run_ids, check)
        rerun_once = functools.partial(
            _rerun_timing_once, check, select_probe=_select_probe, classify_settled=_classify_settled
        )
        return _retry_timing_noise(context.log, record, ci_status, eligible, rerun_once)
    except Exception as exc:
        logger.warning("final head CI record failed (%s)", type(exc).__name__)
        return final_head_record("unknown", CredentialRedactor.redact_text(str(exc))[:MAX_REASON_CHARS])


def format_final_head_ci(record: Mapping[str, Any] | None) -> str:
    recorded: Mapping[str, Any] = record or {}
    state = recorded.get("state", "skipped")
    reason = recorded.get("reason") or ""
    if state == "success":
        return "final head CI: success"
    if state == "failed":
        details = recorded.get("failed_details") or [failure_detail(n, None) for n in recorded["failed_checks"]]
        return f"final head CI: failed: {', '.join(describe_failure(d) for d in details)}"
    return f"final head CI: {state}" + (f" ({reason})" if reason else "")
