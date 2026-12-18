from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_gate_calibration import (
    CALIBRATION_REPORT_STALE,
    CarriedReportReader,
    GatedPullRequest,
    HeadMoveRule,
    stale_carried_report_cause,
)
from sandbox_executor.flow.github.adapter import CI_CHECK_FIELDS, GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.ci_policy import _extract_failed_ci_check_names, summarise_ci_checks
from sandbox_executor.plan_paths import CALIBRATION_REPORT_SUFFIX, PLANS_DIR
from sandbox_executor.redaction import redact_agent_secrets

DEFAULT_PENDING_CHECK_WAIT_SECONDS = 2700.0
PENDING_CHECK_POLL_SECONDS = 30.0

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


@dataclass(frozen=True)
class GateSeams:
    adapter: GitHubAdapter
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    pending_wait_seconds: float = DEFAULT_PENDING_CHECK_WAIT_SECONDS
    read_carried_report: CarriedReportReader | None = None
    head_move_rule: HeadMoveRule | None = None


def _pr_target(execution_branch: str, review_pr_number: int | None) -> str:
    if isinstance(review_pr_number, int) and review_pr_number > 0:
        return str(review_pr_number)
    return execution_branch


def _with_failure(verdict: TerminalVerdict, reason: str, cause: str) -> TerminalVerdict:
    return replace(verdict, ready=False, reason=reason, cause=cause)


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
    if view.get("isDraft"):
        return "draft_pull_request", "the pull request is a draft"
    mergeable = str(view.get("mergeable") or "UNKNOWN").upper()
    merge_state_status = str(view.get("mergeStateStatus") or "UNKNOWN").upper()
    if mergeable == "CONFLICTING" or merge_state_status == "DIRTY":
        return "conflicting_pull_request", "the pull request conflicts with its target branch"
    if merge_state_status == "BEHIND":
        return "behind_pull_request", "the pull request branch is behind its target branch"
    if merge_state_status == "UNKNOWN" or mergeable == "UNKNOWN":
        return "unknown_mergeability", "the pull request mergeability could not be determined"
    return None


def _diff_paths(adapter: GitHubAdapter, target: str) -> list[str] | None:
    proc = adapter.gh(["pr", "diff", target, "--name-only"])
    if proc.returncode != 0:
        return None
    return [line.strip() for line in str(proc.stdout or "").splitlines() if line.strip()]


def _carries_calibration_report(paths: Sequence[str]) -> bool:
    return any(path.startswith(f"{PLANS_DIR}/") and path.endswith(CALIBRATION_REPORT_SUFFIX) for path in paths)


def _calibration_failure(observed: TerminalVerdict, paths: list[str] | None) -> TerminalVerdict:
    if paths is None:
        return _with_failure(observed, "calibration_report_missing", "the pull request diff could not be read")
    cause = f"the pull request diff carries no plans/*{CALIBRATION_REPORT_SUFFIX} report"
    return _with_failure(observed, "calibration_report_missing", cause)


def _fetch_raw_checks(adapter: GitHubAdapter, target: str) -> list[dict[str, Any]] | None:
    proc = adapter.gh(["pr", "checks", target, "--json", CI_CHECK_FIELDS])
    data = parse_gh_json(proc.stdout)
    return data if isinstance(data, list) else None


def _await_settled_checks(seams: GateSeams, target: str, rollup: dict[str, Any]) -> dict[str, Any] | None:
    deadline = seams.clock() + seams.pending_wait_seconds
    while rollup["pending"] > 0 and seams.clock() < deadline:
        seams.sleep(PENDING_CHECK_POLL_SECONDS)
        raw = _fetch_raw_checks(seams.adapter, target)
        if raw is None:
            return None
        rollup = summarise_ci_checks(raw)
    return rollup


def _verdict_after_settled_checks(seams: GateSeams, observed: TerminalVerdict) -> TerminalVerdict:
    rollup = observed.ci or {}
    if failed := _extract_failed_ci_check_names(rollup):
        return _with_failure(observed, "checks_failed", f"CI check '{failed[0]}' failed")
    if rollup.get("pending", 0) > 0:
        waited = int(seams.pending_wait_seconds)
        cause = f"CI checks still pending after {waited} seconds (fail closed)"
        return _with_failure(observed, "checks_still_pending", cause)
    return observed


def _settle_ci(seams: GateSeams, target: str, observed: TerminalVerdict) -> TerminalVerdict:
    raw = _fetch_raw_checks(seams.adapter, target)
    if raw is None:
        return _with_failure(observed, "checks_unreadable", _NO_CHECKS_CAUSE)
    rollup = summarise_ci_checks(raw)
    observed = replace(observed, ci=rollup)
    if rollup["failed"] == 0 and rollup["pending"] > 0:
        settled = _await_settled_checks(seams, target, rollup)
        if settled is None:
            return _with_failure(observed, "checks_unreadable", _NO_CHECKS_CAUSE)
        observed = replace(observed, ci=settled)
    return _verdict_after_settled_checks(seams, observed)


def evaluate_terminal_gate(seams: GateSeams, execution_branch: str, review_pr_number: int | None) -> TerminalVerdict:
    target = _pr_target(execution_branch, review_pr_number)
    view = _view_pull_request(seams.adapter, target)
    if view is None:
        return _with_failure(TerminalVerdict(), "no_pull_request", f"no pull request found for {target}")
    observed = _observed_from_view(view)
    if failure := _view_failure(view):
        return _with_failure(observed, *failure)
    paths = _diff_paths(seams.adapter, target)
    observed = replace(observed, calibration=paths is not None and _carries_calibration_report(paths))
    if not observed.calibration:
        return _calibration_failure(observed, paths)
    base_branch = str(view.get("baseRefName") or "")
    gated = GatedPullRequest(
        seams.adapter.repo_dir, observed.head_sha, base_branch, execution_branch, tuple(paths or ())
    )
    if stale_cause := stale_carried_report_cause(gated, seams.read_carried_report, seams.head_move_rule):
        return _with_failure(observed, CALIBRATION_REPORT_STALE, stale_cause)
    return _settle_ci(seams, target, observed)


def terminal_gate_report_line(verdict: TerminalVerdict) -> str:
    pr = f"PR #{verdict.pr_number}" if verdict.pr_number else "no pull request"
    rollup = f"ci {verdict.ci['passed']}/{verdict.ci['total']} passed" if verdict.ci else "ci not measured"
    mergeability = f"mergeable {verdict.merge_state}" if verdict.merge_state else "mergeability unknown"
    calibration = "calibration report in head" if verdict.calibration else "calibration report missing from head"
    outcome = "ready" if verdict.ready else f"not ready: {verdict.cause}"
    return redact_agent_secrets(f"holon flow terminal gate: {pr}, {rollup}, {mergeability}, {calibration} — {outcome}")
