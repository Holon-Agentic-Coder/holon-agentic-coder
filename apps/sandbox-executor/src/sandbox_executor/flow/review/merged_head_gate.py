from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sandbox_executor.budgets import resolve_review_ci_wait_seconds
from sandbox_executor.flow.constants import CI_REGISTRATION_POLL_SECONDS
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci import resolve_ci_registration_timeout
from sandbox_executor.flow.github.ci_failure_detail import DetailLookup, parse_run_id
from sandbox_executor.flow.github.ci_head_checks import (
    FAILED,
    PASSED,
    HeadCheck,
    HeadChecksProbe,
    RunRerunner,
    classify_head_checks,
    gh_head_checks_probe,
    is_cancelled,
    is_failed,
    is_pending,
    suite_pending,
)
from sandbox_executor.flow.github.ci_head_reruns import CancelledReruns, gh_run_rerunner
from sandbox_executor.flow.github.ci_slowest_tests import SlowestLookup
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy, next_poll_interval
from sandbox_executor.flow.github.ci_wait_timing import _gh_timing_lookup, _slowest_suffix
from sandbox_executor.flow.review.consensus_withdrawal import WithdrawalSeams
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams
from sandbox_executor.knowledge import CredentialRedactor

logger = logging.getLogger(__name__)

MAX_REASON_CHARS = 300
RERUN_START_POLL_SECONDS = 5.0
_DEFAULT_RERUN_SETTLE_SECONDS = 300.0
_QUEUED_STATUS = "queued"


@dataclass(frozen=True)
class MergedHeadSeams:
    proxy_env: Mapping[str, str] = field(default_factory=dict)
    policy: CiWaitPolicy | None = None
    probe: HeadChecksProbe | None = None
    rerun_dispatcher: RunRerunner | None = None
    registration_timeout: float | None = None
    rerun_settle_window: float | None = None
    head_reader: Callable[[], str | None] | None = None
    bookkeeping_move: Callable[[str, str], bool] | None = None
    withdrawal: WithdrawalSeams | None = None
    detail_lookup: DetailLookup | None = None
    slowest_lookup: SlowestLookup | None = None
    baseline: BaselineSeams | None = None


def _run_entry(check: Mapping[str, Any]) -> dict[str, Any]:
    conclusion = check.get("status") if is_pending(check) else check.get("conclusion")
    return {
        "run_id": check.get("run_id"),
        "check_run_id": check.get("check_run_id"),
        "name": check.get("name"),
        "conclusion": conclusion or "unknown",
    }


def gate_record(
    state: str, head_sha: str, checks: list[HeadCheck], reruns: list[str], reason: str = ""
) -> dict[str, Any]:
    bounded = CredentialRedactor.redact_text(reason)[:MAX_REASON_CHARS]
    runs = [_run_entry(check) for check in checks]
    return {"state": state, "head_sha": head_sha, "runs": runs, "reruns": list(reruns), "reason": bounded}


# why: a gate that did not wait still records itself, so the Stage 5 payload always carries the key.
def skipped_record(head_sha: str | None, reason: str) -> dict[str, Any]:
    return gate_record("skipped", str(head_sha or ""), [], [], reason)


def stage4_ci_record(context: FlowContext, head: str) -> dict[str, Any]:
    review = context.stage_results.get("review")
    checks = ((review.payload.get("ci_checks") if review else None) or {}).get("checks") or []
    runs = [
        {
            "run_id": parse_run_id(c.get("link")),
            "check_run_id": None,
            "name": c.get("name"),
            "conclusion": c.get("bucket"),
        }
        for c in checks
        if isinstance(c, dict)
    ]
    reason = "no merge since approval: Stage 5 relies on the Stage 4 CI of the approved head"
    return {"state": "stage4", "head_sha": head, "runs": runs, "reruns": [], "reason": reason}


def _settle(checks: list[HeadCheck], reruns: CancelledReruns) -> tuple[str, str] | None:
    state = classify_head_checks(checks)
    if state in (FAILED, PASSED):
        return state, ""
    error = reruns.retrigger(checks)
    return ("failed_closed", error) if error else None


@dataclass
class _PollState:
    head_sha: str
    policy: CiWaitPolicy
    probe: HeadChecksProbe
    reruns: CancelledReruns
    registration: float
    deadline: float
    rerun_settle_window: float
    queued_credit: float = 0.0


def _default_policy(repo_dir: str, seams: MergedHeadSeams) -> CiWaitPolicy:
    check_timing = _gh_timing_lookup(repo_dir, seams.proxy_env) if seams.probe is None else None
    budget = resolve_review_ci_wait_seconds(os.environ)
    return CiWaitPolicy(budget, check_timing=check_timing, queued_allowance_seconds=budget)


def _build_poll_state(context: FlowContext, repo_dir: str, head_sha: str, seams: MergedHeadSeams) -> _PollState:
    policy = seams.policy or _default_policy(repo_dir, seams)
    probe = seams.probe or gh_head_checks_probe(repo_dir, seams.proxy_env)
    reruns = CancelledReruns(seams.rerun_dispatcher or gh_run_rerunner(repo_dir, seams.proxy_env), context.log)
    registration = policy.clock() + resolve_ci_registration_timeout(seams.registration_timeout)
    deadline = registration + max(0.0, policy.budget_seconds)
    rerun_settle_window = (
        max(0.0, seams.rerun_settle_window)
        if seams.rerun_settle_window is not None
        else min(max(0.0, policy.budget_seconds), _DEFAULT_RERUN_SETTLE_SECONDS)
    )
    return _PollState(
        head_sha=head_sha,
        policy=policy,
        probe=probe,
        reruns=reruns,
        registration=registration,
        deadline=deadline,
        rerun_settle_window=rerun_settle_window,
    )


def _initial_poll_interval(policy: CiWaitPolicy) -> float:
    interval = policy.poll_interval if policy.poll_interval > 0 else CI_REGISTRATION_POLL_SECONDS
    if policy.ceiling > 0:
        return min(interval, policy.ceiling)
    return interval


def _unsettled_check_names(checks: list[HeadCheck]) -> str:
    names: list[str] = []
    for check in checks:
        if is_pending(check) or is_cancelled(check) or suite_pending(check):
            names.append(str(check.get("name")))
    return ", ".join(names)


def _timeout_gate_record(state: _PollState, probed: list[HeadCheck] | None, now: float) -> dict[str, Any] | None:
    if probed is None and now >= state.deadline:
        return gate_record(
            "unknown", state.head_sha, [], state.reruns.run_ids, "the checks on the head could not be read"
        )
    if probed is not None and not probed and now >= state.registration:
        return gate_record(
            "unknown", state.head_sha, [], state.reruns.run_ids, "no check run on the head could be read"
        )
    if probed is not None and now >= state.deadline:
        reason = f"checks still unsettled when the CI wait budget ran out: {_unsettled_check_names(probed)}"
        return gate_record("pending", state.head_sha, probed, state.reruns.run_ids, reason)
    return None


def _only_queued(checks: list[HeadCheck]) -> bool:
    unsettled = [check for check in checks if is_pending(check) or is_cancelled(check)]
    return bool(unsettled) and all(check.get("status") == _QUEUED_STATUS for check in unsettled)


def _credit_queued(state: _PollState, probed: list[HeadCheck] | None, slept: float) -> None:
    if not probed or not _only_queued(probed):
        return
    credit = min(slept, max(0.0, state.policy.queued_allowance_seconds) - state.queued_credit)
    if credit > 0:
        state.queued_credit += credit
        state.deadline += credit


def _sleep_step(state: _PollState, probed: list[HeadCheck] | None, interval: float, now: float) -> float:
    # why: a failed probe keeps polling until the CI wait deadline, not the registration timeout.
    until = state.registration if probed is not None and not probed else state.deadline
    awaiting_rerun = state.reruns.awaiting_rerun_start
    pause = min(interval, RERUN_START_POLL_SECONDS) if awaiting_rerun else interval
    slept = max(0.0, min(pause, until - now))
    state.policy.sleep(slept)
    _credit_queued(state, probed, slept)
    return interval if awaiting_rerun else next_poll_interval(interval, state.policy.ceiling)


def _with_slowest_check(record: dict[str, Any], checks: list[HeadCheck], policy: CiWaitPolicy) -> dict[str, Any]:
    entries = [{"name": c.get("name"), "link": f"/actions/runs/{c['run_id']}"} for c in checks if c.get("run_id")]
    suffix = _slowest_suffix(entries, policy.check_timing)
    return {**record, "slowest_check": suffix} if suffix else record


def _poll_head(context: FlowContext, repo_dir: str, head_sha: str, seams: MergedHeadSeams) -> dict[str, Any]:
    state = _build_poll_state(context, repo_dir, head_sha, seams)
    record = _poll_until_settled(state, head_sha)
    if state.queued_credit > 0:
        context.log(
            f"Merged-head CI wait credited {state.queued_credit:g}s while every pending check sat queued for a runner "
            f"(allowance {state.policy.queued_allowance_seconds:g}s)."
        )
    return record


def _poll_until_settled(state: _PollState, head_sha: str) -> dict[str, Any]:
    interval = _initial_poll_interval(state.policy)
    while True:
        probed = state.probe(head_sha)
        checks = probed or []
        dispatched_before = len(state.reruns.run_ids)
        settled = _settle(checks, state.reruns) if checks else None
        if settled is not None:
            record = gate_record(settled[0], head_sha, checks, state.reruns.run_ids, settled[1])
            return _with_slowest_check(record, checks, state.policy)
        now = state.policy.clock()
        if len(state.reruns.run_ids) > dispatched_before:
            # why: a bounded settle window avoids an immediate pending abort when a rerun triggers near expiry
            state.deadline = max(state.deadline, now + state.rerun_settle_window)
        timed_out = _timeout_gate_record(state, probed, now)
        if timed_out is not None:
            return timed_out
        interval = _sleep_step(state, probed, interval, now)


# why: Stage 4's approval no longer covers a merged or moved head; an error is ``unknown`` and fails Stage 5 closed.
def gate_merged_head_ci(
    context: FlowContext, repo_dir: str, head_sha: str, seams: MergedHeadSeams | None = None
) -> dict[str, Any]:
    try:
        return _poll_head(context, repo_dir, head_sha, seams or MergedHeadSeams())
    except Exception as exc:
        logger.warning("merged head poll failed (%s)", type(exc).__name__)
        return gate_record("unknown", head_sha, [], [], str(exc))


def format_merged_head_ci(record: Mapping[str, Any]) -> str:
    runs = ", ".join(
        f"{run.get('name')} (run {run.get('run_id') or 'n/a'}, check run {run.get('check_run_id')}): "
        f"{run.get('conclusion')}"
        for run in record.get("runs") or []
    )
    line = f"Merged-head CI on {record.get('head_sha') or 'unknown head'}: {record.get('state')}"
    line += f"; runs: {runs}" if runs else "; no runs"
    line += record.get("slowest_check") or ""
    if record.get("reruns"):
        line += f"; re-triggered: {', '.join(record['reruns'])}"
    return line + (f" ({record['reason']})" if record.get("reason") else "")


def _wait_for_rerun_start(context: FlowContext, head: str, names: set[str], seams: MergedHeadSeams) -> None:
    probe = seams.probe or gh_head_checks_probe(context.target_worktree, seams.proxy_env)
    policy = seams.policy or CiWaitPolicy(resolve_review_ci_wait_seconds(os.environ))
    deadline = policy.clock() + resolve_ci_registration_timeout(seams.registration_timeout)
    while any(is_failed(c) and c.get("name") in names for c in probe(head) or []):
        remaining = deadline - policy.clock()
        if remaining <= 0:
            return
        policy.sleep(max(0.0, min(RERUN_START_POLL_SECONDS, remaining)))
