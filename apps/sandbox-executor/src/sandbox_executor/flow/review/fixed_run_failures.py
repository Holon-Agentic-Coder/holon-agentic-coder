from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.github.ci_failure_detail import DetailLookup, gh_detail_lookup, parse_run_id
from sandbox_executor.flow.github.ci_head_checks import _run_gh
from sandbox_executor.flow.github.ci_shard_fold import _RED_SHARD_LINKS
from sandbox_executor.flow.github.ci_wait import pending_checks_by_name, wait_for_pending_ci
from sandbox_executor.flow.github.stage5_test_failure import check_log_failures
from sandbox_executor.flow.review.carried_findings import deserialize_carried
from sandbox_executor.flow.review.ci_failure_routing import (
    DEFECT,
    _failed_runs_from_status,
    classify_ci_failure,
)
from sandbox_executor.github_token import GH_ERRORS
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
_JOB_ID_PATTERN = re.compile(r"/job/(\d+)")
_LOG_TAIL_LINES = 25
_LOG_TAIL_CHARS = 1500
# why: queued macos-latest legs of a superseded head held the resolver push for 20-30 min; the next head's CI re-checks
FIXED_RUN_SETTLE_BUDGET_SECONDS = 180.0
# why: the broad-except ratchet allows none here; these are what a gh probe, run lookup or bad payload raise
_SETTLE_ERRORS = (OSError, LookupError, ValueError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError)


LogLookup = Callable[[dict[str, Any]], "str | None"]


def _failed_log(argv: list[str], repo_dir: str, proxy_env: Mapping[str, str]) -> str | None:
    try:
        proc = _run_gh(argv, repo_dir, proxy_env)
    # why: a job log that cannot be read must not lose the logs of the other red shards
    except GH_ERRORS:
        return None
    return proc.stdout if proc.returncode == 0 and proc.stdout.strip() else None


def gh_failed_log_lookup(repo_dir: str, proxy_env: Mapping[str, str]) -> LogLookup:
    def job_log(link: str) -> str | None:
        run_id, job = parse_run_id(link), _JOB_ID_PATTERN.search(link)
        if run_id is None or job is None:
            return None
        return _failed_log(["gh", "run", "view", run_id, "--job", job.group(1), "--log-failed"], repo_dir, proxy_env)

    def lookup(check: dict[str, Any]) -> str | None:
        run_id = parse_run_id(check.get("link"))
        if run_id is None:
            return None
        links = check.get(_RED_SHARD_LINKS) or [check.get("link")]
        if logs := [log for link in links if (log := job_log(str(link)))]:
            # why: only the end of the text is kept as the log tail, so a log that names a failing test goes last
            return "\n".join(sorted(logs, key=lambda log: bool(check_log_failures(log)[0])))
        return _failed_log(["gh", "run", "view", run_id, "--log-failed"], repo_dir, proxy_env)

    return lookup


def _log_tail(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()][-_LOG_TAIL_LINES:]
    return redact_agent_secrets("\n".join(lines))[-_LOG_TAIL_CHARS:]


def _log_evidence(check: dict[str, Any], lookup: LogLookup) -> tuple[list[str], str]:
    try:
        output = lookup(check)
    # why: an unreadable log only loses its own evidence, never the rest of the record or the push
    except _SETTLE_ERRORS:
        output = None
    if not output:
        return [], ""
    ids, text = check_log_failures(output)
    return list(ids), _log_tail(text)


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
    policy = replace(
        inputs.ci_policy,
        budget_seconds=min(inputs.ci_policy.budget_seconds, FIXED_RUN_SETTLE_BUDGET_SECONDS),
    )
    settled, wait = wait_for_pending_ci(context, inputs.probe_ci, probed, policy, stop_on_failure=False)
    if wait.exhausted:
        names = ", ".join(wait.pending_checks) or "unnamed"
        context.log(
            f"[Review Loop] Fixed-run settle budget ({policy.budget_seconds:g}s) spent before the resolver push; "
            f"still pending: {names}; left to the next head's CI."
        )
    return settled


def _check_entry(check: dict[str, Any], lookup: DetailLookup, log_lookup: LogLookup) -> dict[str, Any]:
    run = _failed_runs_from_status({"checks": [check]})[0]
    try:
        detail = lookup({"name": run.name, "link": f"/actions/runs/{run.run_id}"}) if run.run_id else None
        failed_steps = [str(step) for step in (detail or {}).get("failed_steps") or []]
        classification = classify_ci_failure([run], lambda _check: detail)
    # why: one unreadable run must not lose the rest of the record, and an unread failure is never assumed noise
    except _SETTLE_ERRORS:
        failed_steps, classification = [], DEFECT
    failing_test_ids, log_tail = _log_evidence(check, log_lookup)
    return {
        "name": run.name,
        "run_id": run.run_id,
        "conclusion": run.conclusion,
        "failed_steps": failed_steps,
        "classification": classification,
        "failing_test_ids": failing_test_ids,
        "log_tail": log_tail,
    }


def _check_entries(settled: Mapping[str, Any], inputs: CiInspectionInputs) -> list[dict[str, Any]]:
    failed = [check for check in settled.get("checks") or [] if _bucket_of(check) in _FAILED_BUCKETS]
    detail_lookup = inputs.detail_lookup or gh_detail_lookup(inputs.repo_dir, inputs.proxy_env)
    log_lookup = inputs.log_lookup or gh_failed_log_lookup(inputs.repo_dir, inputs.proxy_env)
    return [_check_entry(check, detail_lookup, log_lookup) for check in failed]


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
    now: Callable[[], datetime] = datetime.now,
) -> None:
    if ci_status.get("source") != GITHUB_CLI_SOURCE or not fixed_head_sha:
        return
    # why: the settle only adds evidence for the next pass; a probe or lookup error must let the push go ahead as before
    try:
        settled = _settled_status(context, inputs)
        if settled is None:
            return
        record = {
            "checks": _check_entries(settled, inputs),
            "handed": _names_in_buckets(ci_status, _FAILED_BUCKETS),
            "pending": list(pending_checks_by_name(settled)),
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


def _failing_test_ids(entry: Mapping[str, Any]) -> list[str]:
    ids = entry.get("failing_test_ids")
    return [str(test_id) for test_id in ids if isinstance(test_id, str)] if isinstance(ids, list) else []


def _recorded_log_tail(entry: Mapping[str, Any]) -> str:
    tail = entry.get("log_tail")
    return tail if isinstance(tail, str) and tail.strip() else ""


def _describe_check(entry: Mapping[str, Any]) -> str:
    steps = entry.get("failed_steps")
    step_names = ", ".join(str(step) for step in steps) if isinstance(steps, list) and steps else "unknown"
    failing_tests = _failing_test_ids(entry)
    tests = f"; failing tests: {', '.join(failing_tests)}" if failing_tests else ""
    tail = _recorded_log_tail(entry)
    log_tail = f"\nlog tail:\n{tail}\n" if tail else ""
    return f"{entry.get('name')} (run {entry.get('run_id') or 'unknown'}; failed steps: {step_names}{tests}){log_tail}"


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
