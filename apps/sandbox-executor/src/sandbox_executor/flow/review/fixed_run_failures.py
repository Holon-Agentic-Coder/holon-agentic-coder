from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.github.ci_failure_detail import DetailLookup, gh_detail_lookup
from sandbox_executor.flow.github.ci_wait import pending_check_names, wait_for_pending_ci
from sandbox_executor.flow.review.carried_findings import deserialize_carried
from sandbox_executor.flow.review.ci_failure_routing import (
    DEFECT,
    FailedRun,
    _failed_runs_from_status,
    classify_ci_failure,
)
from sandbox_executor.redaction import redact_agent_secrets

if TYPE_CHECKING:
    from sandbox_executor.flow.context import FlowContext
    from sandbox_executor.flow.review.carried_findings import FindingRow
    from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs

GITHUB_CLI_SOURCE = "github_cli"
RECORDED_AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_FAILED_BUCKETS = ("fail", "cancel")
_SETTLED_BUCKETS = ("pass", *_FAILED_BUCKETS)
_OFFERED_KEY = "offered_handover"
# why: the broad-except ratchet allows none here; these are what a gh probe, run lookup or bad payload raise
_SETTLE_ERRORS = (OSError, LookupError, ValueError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _detail_lookup(inputs: CiInspectionInputs) -> DetailLookup:
    return inputs.detail_lookup or gh_detail_lookup(inputs.repo_dir, inputs.proxy_env)


def _bucket_of(check: Any) -> str:
    return str(check.get("bucket") or "").lower() if isinstance(check, Mapping) else ""


def _names_in_buckets(ci_status: Mapping[str, Any], buckets: tuple[str, ...]) -> list[str]:
    checks = ci_status.get("checks") or []
    names = (str(check.get("name") or "") for check in checks if _bucket_of(check) in buckets)
    return list(dict.fromkeys(name for name in names if name))


def _settled_status(context: FlowContext, inputs: CiInspectionInputs) -> dict[str, Any] | None:
    probed = inputs.probe_ci()
    if probed.get("source") != GITHUB_CLI_SOURCE:
        context.log("[Review Loop] Pre-push CI probe did not reach GitHub; pushing without settling the fixed run.")
        return None
    if not probed.get("pending", 0):
        return probed
    settled, wait = wait_for_pending_ci(context, inputs.probe_ci, probed, inputs.ci_policy, stop_on_failure=False)
    if wait.exhausted:
        names = ", ".join(wait.pending_checks) or "unnamed"
        context.log(f"[Review Loop] CI wait budget spent before the resolver push; still pending: {names}")
    return settled


def _check_entry(run: FailedRun, lookup: DetailLookup) -> dict[str, Any]:
    try:
        detail = lookup({"name": run.name, "link": f"/actions/runs/{run.run_id}"}) if run.run_id else None
        failed_steps = [str(step) for step in (detail or {}).get("failed_steps") or []]
        classification = classify_ci_failure([run], lambda _check: detail)
    # why: one unreadable run must not lose the rest of the record, and an unread failure is never assumed noise
    except _SETTLE_ERRORS:
        failed_steps, classification = [], DEFECT
    return {
        "name": run.name,
        "run_id": run.run_id,
        "conclusion": run.conclusion,
        "failed_steps": failed_steps,
        "classification": classification,
    }


def _check_entries(settled: Mapping[str, Any], lookup: DetailLookup) -> list[dict[str, Any]]:
    return [_check_entry(run, lookup) for run in _failed_runs_from_status(settled)]


def _record_fixed_run(context: FlowContext, fixed_head_sha: str, record: dict[str, Any]) -> None:
    context.review_state.setdefault("fixed_runs", {})[fixed_head_sha] = record
    context.review_state["last_fixed_head"] = fixed_head_sha


def _log_record(context: FlowContext, fixed_head_sha: str, record: Mapping[str, Any]) -> None:
    failed = [entry["name"] for entry in record["checks"]]
    unseen = [name for name in failed if name not in record["handed"]]
    context.log(
        f"[Review Loop] Fixed head {fixed_head_sha[:12]} run: {len(failed)} failed check(s), "
        f"{len(unseen)} not yet seen by the resolver ({', '.join(unseen) or 'none'}), "
        f"{len(record['pending'])} still pending."
    )


def settle_fixed_run(
    context: FlowContext,
    inputs: CiInspectionInputs,
    ci_status: Mapping[str, Any],
    fixed_head_sha: str,
    now: Callable[[], datetime] = _utc_now,
) -> None:
    if ci_status.get("source") != GITHUB_CLI_SOURCE or not fixed_head_sha:
        return
    # why: the settle only adds evidence for the next pass; a probe or lookup error must let the push go ahead as before
    try:
        settled = _settled_status(context, inputs)
        if settled is None:
            return
        record = {
            "checks": _check_entries(settled, _detail_lookup(inputs)),
            "handed": _names_in_buckets(ci_status, _FAILED_BUCKETS),
            "pending": list(pending_check_names(settled)),
            "recorded_at": now().astimezone(UTC).strftime(RECORDED_AT_FORMAT),
        }
        _record_fixed_run(context, fixed_head_sha, record)
        _log_record(context, fixed_head_sha, record)
    except _SETTLE_ERRORS as exc:
        context.log(f"[Review Loop] Pre-push CI settle failed ({redact_agent_secrets(str(exc))}); pushing anyway.")


def _last_fixed_record(context: FlowContext) -> dict[str, Any] | None:
    fixed_runs = context.review_state.get("fixed_runs")
    head = context.review_state.get("last_fixed_head")
    if not isinstance(fixed_runs, dict) or not isinstance(head, str):
        return None
    record = fixed_runs.get(head)
    return record if isinstance(record, dict) else None


def _handed_names(record: Mapping[str, Any]) -> list[str]:
    handed = record.get("handed")
    return [str(name) for name in handed] if isinstance(handed, list) else []


def _unseen_defects(record: Mapping[str, Any], ci_status: Mapping[str, Any]) -> list[dict[str, Any]]:
    checks = record.get("checks")
    entries = [entry for entry in checks if isinstance(entry, dict)] if isinstance(checks, list) else []
    excluded = {*_handed_names(record), *_names_in_buckets(ci_status, _SETTLED_BUCKETS)}
    unseen = (entry for entry in entries if entry.get("classification") == DEFECT)
    return [entry for entry in unseen if entry.get("name") and entry.get("name") not in excluded]


def _describe_check(entry: Mapping[str, Any]) -> str:
    steps = entry.get("failed_steps")
    step_names = ", ".join(str(step) for step in steps) if isinstance(steps, list) and steps else "unknown"
    return f"{entry.get('name')} (run {entry.get('run_id') or 'unknown'}; failed steps: {step_names})"


def _handover_finding(iteration: int, unseen: list[dict[str, Any]]) -> dict[str, Any]:
    described = "; ".join(_describe_check(entry) for entry in unseen)
    return {
        "id": f"FIND-CI-{iteration:03d}-RUN",
        "severity": "important",
        "path": "",
        "line": None,
        "summary": f"The CI run of the previously fixed head also failed these checks: {described}.",
        "recommendation": "Fix the code so each named check passes, without weakening, skipping or deleting any test.",
    }


def fixed_run_handover(context: FlowContext, iteration: int, ci_status: Mapping[str, Any]) -> list[FindingRow]:
    context.review_state.pop(_OFFERED_KEY, None)
    record = _last_fixed_record(context)
    if record is None:
        return []
    unseen = _unseen_defects(record, ci_status)
    if not unseen:
        return []
    names = [str(entry["name"]) for entry in unseen]
    context.review_state[_OFFERED_KEY] = {"head": context.review_state["last_fixed_head"], "names": names}
    rows, _action_ids = deserialize_carried([_handover_finding(iteration, unseen)])
    return rows


def mark_handed_over(context: FlowContext) -> None:
    # why: a halt or failed pass before this leaves them unseen, so a resumed loop still hands them over
    offered = context.review_state.pop(_OFFERED_KEY, None)
    fixed_runs = context.review_state.get("fixed_runs")
    if not isinstance(offered, dict) or not isinstance(fixed_runs, dict):
        return
    record = fixed_runs.get(offered.get("head"))
    if isinstance(record, dict):
        record["handed"] = [*_handed_names(record), *offered.get("names", [])]
