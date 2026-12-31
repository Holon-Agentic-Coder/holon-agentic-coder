from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_gate_calibration import (
    CALIBRATION_REPORT_STALE,
    CarriedReportReader,
    GatedPullRequest,
    HeadMoveRule,
    carried_reports_to_judge,
    stale_carried_report_cause,
)
from sandbox_executor.flow.calibrate_staleness import _AMENDED_AFTER_APPROVAL
from sandbox_executor.flow.constants import CI_REGISTRATION_POLL_SECONDS
from sandbox_executor.flow.github.adapter import CI_CHECK_FIELDS, GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.ci import resolve_ci_registration_timeout
from sandbox_executor.flow.github.ci_policy import _extract_failed_ci_check_names, summarise_ci_checks
from sandbox_executor.flow.github.ci_unit_step import (
    _await_child_unit_job,
    _await_unit_rollup,
    _unit_job_required_after_wait,
    _UnitJobRule,
    _UnitJobWait,
    _verify_unit_test_step,
)
from sandbox_executor.flow.pr_changed_files import read_head_changed_paths
from sandbox_executor.plan_paths import CALIBRATION_REPORT_SUFFIX
from sandbox_executor.redaction import redact_agent_secrets

DEFAULT_PENDING_CHECK_WAIT_SECONDS = 2700.0
PENDING_CHECK_POLL_SECONDS = 30.0
CHANGED_PATHS_UNREADABLE = "changed_paths_unreadable"

_GATE_PR_VIEW_FIELDS = "number,state,isDraft,headRefOid,baseRefName,mergeable,mergeStateStatus,comments"
_INACTIVE_STATES = frozenset({"MERGED", "CLOSED"})
_NO_CHECKS_CAUSE = "the pull request checks output could not be read (fail closed)"


@dataclass(frozen=True)
class TerminalVerdict:
    ready: bool = True
    reason: str = ""
    cause: str = ""
    pr_number: str = ""
    head_sha: str = ""
    merge_state: str = ""
    ci: dict[str, Any] | None = None
    calibration: bool = False
    comments: tuple[Any, ...] = ()
    awaits_independent_check: bool = False


@dataclass(frozen=True)
class GateSeams:
    adapter: GitHubAdapter
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    pending_wait_seconds: float = DEFAULT_PENDING_CHECK_WAIT_SECONDS
    read_carried_report: CarriedReportReader | None = None
    head_move_rule: HeadMoveRule | None = None
    unit_job_rule: _UnitJobRule = field(default_factory=_UnitJobRule)


def _pr_target(execution_branch: str, review_pr_number: int | None) -> str:
    if isinstance(review_pr_number, int) and review_pr_number > 0:
        return str(review_pr_number)
    return execution_branch


def _view_pull_request(adapter: GitHubAdapter, target: str) -> dict[str, Any] | None:
    proc = adapter.gh(["pr", "view", target, "--json", _GATE_PR_VIEW_FIELDS])
    data = parse_gh_json(proc.stdout)
    return data if isinstance(data, dict) else None


def _observed_from_view(view: dict[str, Any]) -> TerminalVerdict:
    mergeable = str(view.get("mergeable") or "UNKNOWN").upper()
    merge_state_status = str(view.get("mergeStateStatus") or "UNKNOWN").upper()
    comments = view.get("comments")
    return TerminalVerdict(
        pr_number=str(view.get("number") or ""),
        head_sha=str(view.get("headRefOid") or ""),
        merge_state=f"{mergeable}/{merge_state_status}",
        comments=tuple(comments) if isinstance(comments, list) else (),
    )


def _view_failure(view: dict[str, Any]) -> tuple[str, str] | None:
    state = str(view.get("state") or "").upper()
    if state in _INACTIVE_STATES:
        return "pull_request_not_open", f"the pull request is {state.lower()}"
    mergeable = str(view.get("mergeable") or "UNKNOWN").upper()
    merge_state_status = str(view.get("mergeStateStatus") or "UNKNOWN").upper()
    if mergeable == "CONFLICTING" or merge_state_status == "DIRTY":
        return "conflicting_pull_request", "the pull request conflicts with its target branch"
    if merge_state_status == "BEHIND":
        return "behind_pull_request", "the pull request branch is behind its target branch"
    if merge_state_status == "UNKNOWN" or mergeable == "UNKNOWN":
        return "unknown_mergeability", "the pull request mergeability could not be determined"
    return None


def changed_paths_unreadable_cause(failure: str) -> str:
    single_line_failure = " ".join(failure.split())
    return f"the changed paths of the pull request could not be read: {single_line_failure}"


def _fetch_raw_checks(adapter: GitHubAdapter, target: str) -> list[dict[str, Any]] | None:
    proc = adapter.gh(["pr", "checks", target, "--json", CI_CHECK_FIELDS])
    data = parse_gh_json(proc.stdout)
    return data if isinstance(data, list) else None


def _await_settled_checks(seams: GateSeams, target: str, rollup: dict[str, Any]) -> dict[str, Any] | None:
    if rollup["failed"] > 0:
        return rollup
    deadline = seams.clock() + seams.pending_wait_seconds
    while rollup["pending"] > 0 and seams.clock() < deadline:
        seams.sleep(PENDING_CHECK_POLL_SECONDS)
        raw = _fetch_raw_checks(seams.adapter, target)
        if raw is None:
            return None
        rollup = summarise_ci_checks(raw)
    return rollup


def _verdict_after_settled_checks(seams: GateSeams, observed: TerminalVerdict, exempt: bool) -> TerminalVerdict:
    rollup = observed.ci or {}
    if failed := _extract_failed_ci_check_names(rollup):
        return replace(observed, ready=False, reason="checks_failed", cause=f"CI check '{failed[0]}' failed")
    if rollup.get("pending", 0) > 0:
        waited = int(seams.pending_wait_seconds)
        cause = f"CI checks still pending after {waited} seconds (fail closed)"
        return replace(observed, ready=False, reason="checks_still_pending", cause=cause)
    required = _unit_job_required_after_wait(seams.unit_job_rule, rollup, exempt)
    passed, unmeasured_reason = _verify_unit_test_step(
        rollup, seams.adapter.repo_dir, observed.head_sha, seams.adapter, require_unit_job=required
    )
    if not passed or rollup.get("measured") is False or not rollup.get("all_passed"):
        cause = unmeasured_reason or str(rollup.get("unknown_reason") or "CI checks were not measured")
        return replace(observed, ready=False, reason="checks_not_measured", cause=cause)
    return observed


def _unit_job_wait(seams: GateSeams, target: str) -> _UnitJobWait:
    def fresh_rollup() -> dict[str, Any] | None:
        raw = _fetch_raw_checks(seams.adapter, target)
        return summarise_ci_checks(raw) if raw is not None else None

    timeout = resolve_ci_registration_timeout()
    return _UnitJobWait(fresh_rollup, seams.clock, seams.sleep, timeout, CI_REGISTRATION_POLL_SECONDS)


def _settle_ci(seams: GateSeams, target: str, observed: TerminalVerdict) -> TerminalVerdict:
    raw = _fetch_raw_checks(seams.adapter, target)
    if raw is None:
        return replace(observed, ready=False, reason="checks_unreadable", cause=_NO_CHECKS_CAUSE)
    wait = _unit_job_wait(seams, target)
    rollup, exempt = _await_child_unit_job(seams.unit_job_rule, summarise_ci_checks(raw), wait)
    settled = _await_settled_checks(seams, target, rollup)
    if settled is not None:
        with_unit_rollup = _await_unit_rollup(seams.unit_job_rule, settled, wait)
        if with_unit_rollup is not settled:
            rollup = with_unit_rollup
            settled = _await_settled_checks(seams, target, rollup)
    if settled is None:
        return replace(observed, ci=rollup, ready=False, reason="checks_unreadable", cause=_NO_CHECKS_CAUSE)
    return _verdict_after_settled_checks(seams, replace(observed, ci=settled), exempt)


def evaluate_terminal_gate(seams: GateSeams, execution_branch: str, review_pr_number: int | None) -> TerminalVerdict:
    target = _pr_target(execution_branch, review_pr_number)
    view = _view_pull_request(seams.adapter, target)
    if view is None:
        return TerminalVerdict(ready=False, reason="no_pull_request", cause=f"no pull request found for {target}")
    observed = _observed_from_view(view)
    if failure := _view_failure(view):
        reason, cause = failure
        return replace(observed, ready=False, reason=reason, cause=cause)
    paths = read_head_changed_paths(seams.adapter.gh, observed.pr_number, seams.adapter.repo_dir, seams.sleep)
    if isinstance(paths, str):
        cause = changed_paths_unreadable_cause(paths)
        return replace(observed, ready=False, reason=CHANGED_PATHS_UNREADABLE, cause=cause)
    observed = replace(observed, calibration=bool(carried_reports_to_judge(paths, execution_branch)))
    if not observed.calibration:
        cause = f"the pull request diff carries no plans/*{CALIBRATION_REPORT_SUFFIX} report"
        return replace(observed, ready=False, reason="calibration_report_missing", cause=cause)
    base_branch = str(view.get("baseRefName") or "")
    gated = GatedPullRequest(seams.adapter.repo_dir, observed.head_sha, base_branch, execution_branch, paths)
    if stale_cause := stale_carried_report_cause(gated, seams.read_carried_report, seams.head_move_rule):
        if _AMENDED_AFTER_APPROVAL in stale_cause:
            stale_cause = f"the intent was amended after the approval, so the review must run again: {stale_cause}"
        return replace(observed, ready=False, reason=CALIBRATION_REPORT_STALE, cause=stale_cause)
    return _held_for_independent_check(view, _settle_ci(seams, target, observed))


def _held_for_independent_check(view: dict[str, Any], verdict: TerminalVerdict) -> TerminalVerdict:
    if not verdict.ready or not view.get("isDraft"):
        return verdict
    return replace(verdict, cause="the pull request is a draft", awaits_independent_check=True)


def _calibration_phrase(verdict: TerminalVerdict) -> str:
    if verdict.reason == CHANGED_PATHS_UNREADABLE:
        return "calibration report not checked"
    return "calibration report in head" if verdict.calibration else "calibration report missing from head"


def _outcome_phrase(verdict: TerminalVerdict) -> str:
    if verdict.awaits_independent_check:
        return f"finished, waits for the independent check: {verdict.cause}"
    return "ready" if verdict.ready else f"not ready: {verdict.cause}"


def terminal_gate_report_line(verdict: TerminalVerdict) -> str:
    pr = f"PR #{verdict.pr_number}" if verdict.pr_number else "no pull request"
    rollup = f"ci {verdict.ci['passed']}/{verdict.ci['total']} passed" if verdict.ci else "ci not measured"
    mergeability = f"mergeable {verdict.merge_state}" if verdict.merge_state else "mergeability unknown"
    calibration = _calibration_phrase(verdict)
    outcome = _outcome_phrase(verdict)
    return redact_agent_secrets(f"holon flow terminal gate: {pr}, {rollup}, {mergeability}, {calibration} — {outcome}")
