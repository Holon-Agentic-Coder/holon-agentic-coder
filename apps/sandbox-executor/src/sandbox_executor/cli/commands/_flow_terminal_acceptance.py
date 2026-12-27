from __future__ import annotations

import sys
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_acceptance_failure import (
    acceptance_record_failed_result,
    changed_paths_not_read_result,
    criteria_not_parsed_result,
    issue_not_fetched_result,
    record_missing_result,
    unverified_evidence_fields,
)
from sandbox_executor.cli.commands._flow_terminal_attestation import (
    resolution_evidence_marker,
    resolution_header,
    resolution_marker,
    resolution_row,
)
from sandbox_executor.cli.commands._flow_terminal_evidence import (
    UNVERIFIED_REASONS,
    PullRequestEvidence,
    evaluate_boxes,
)
from sandbox_executor.cli.commands._flow_terminal_gate import (
    TerminalVerdict,
    _fetch_raw_checks,
    _observed_from_view,
    _view_pull_request,
)
from sandbox_executor.cli.commands._flow_terminal_pr_section import (
    acceptance_summary,
    holds_pull_request_section,
    place_pull_request_section,
    pull_request_section,
)
from sandbox_executor.cli.commands._flow_terminal_record import (
    ACCEPTANCE_CRITERIA_NOT_PARSED,
    asked_texts,
    bare_test_nodes,
    cited_test_exists,
    deleted_or_renamed_at_head,
    exists_at_head,
    file_exists_at_head,
    recorded_verdicts,
    resolves_to_source_code_name,
    slice_card_delivers,
    test_exists_at_head,
)
from sandbox_executor.cli.commands._flow_terminal_untick import (
    CheckboxEditLog,
    is_stale_engine_tick,
    rollback_checkbox_edits,
    sync_checkbox_lines,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.criterion_evidence import EarlierReports, read_earlier_reports, tracked_paths_at_head
from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.issue_criteria import (
    collect_issue_boxes,
    comment_numeric_id,
    intent_criteria,
    is_superseded,
    issue_attestations,
    pull_request_is_merged,
    resolve_issue_number,
)
from sandbox_executor.flow.pr_changed_files import read_head_changed_paths
from sandbox_executor.flow.review.acceptance_check import review_consensus
from sandbox_executor.redaction import redact_agent_secrets

_COMMENTS_ENDPOINT = "repos/{owner}/{repo}/issues/comments"
STALE_TICK_ERROR = "stale_tick_error"
ROLLBACK_FAILED_CAUSE = "the checkbox rollback failed"

# why: _flow_terminal_card_move still imports the old private name.
_resolve_issue_number = resolve_issue_number


@dataclass(frozen=True)
class _SyncTarget:
    adapter: GitHubAdapter
    issue_number: int
    issue_data: dict[str, Any]
    verdict: TerminalVerdict
    earlier: EarlierReports


@dataclass(frozen=True)
class _EvaluatedIssue:
    target: _SyncTarget
    boxes: list[dict[str, Any]]
    record_missing_cause: str | None


def _is_ci_green(verdict: TerminalVerdict) -> bool:
    if isinstance(ci_green := getattr(verdict, "ci_green", None), bool):
        return ci_green
    ci = verdict.ci
    return isinstance(ci, dict) and ci.get("failed") == 0 and ci.get("pending") == 0 and int(ci.get("total") or 0) > 0


def _write_engine_changes(
    target: _SyncTarget, evaluated: list[dict[str, Any]], section: str | None, edit_log: CheckboxEditLog
) -> str | None:
    proc = target.adapter.gh(["issue", "view", str(target.issue_number), "--json", "body"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    if not isinstance(data, dict):
        return "the issue body re-read failed"
    fresh_body = str(data.get("body") or "")
    synced_body = sync_checkbox_lines(fresh_body, evaluated, target.earlier.engine_ticks)
    if synced_body is None:
        return "the issue body changed during the gate"
    written_body = synced_body if section is None else place_pull_request_section(synced_body, section)
    if written_body == fresh_body:
        return None
    edited = target.adapter.gh(["issue", "edit", str(target.issue_number), "--body", written_body])
    if edited.returncode != 0:
        return "the issue body edit failed"
    if synced_body != fresh_body:
        edit_log.issue_body_before_edit = fresh_body
    return None


def _read_comment_body(adapter: GitHubAdapter, comment_id: str) -> str | None:
    proc = adapter.gh(["api", f"{_COMMENTS_ENDPOINT}/{comment_id}"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    return str(data.get("body") or "") if isinstance(data, dict) else None


def _sync_comment_boxes(target: _SyncTarget, evaluated: list[dict[str, Any]], edit_log: CheckboxEditLog) -> bool:
    changed = [
        b
        for b in evaluated
        if b["source"] == "comment"
        and ((b["met"] and not b["was_checked"]) or is_stale_engine_tick(b, target.earlier.engine_ticks))
    ]
    all_recorded = all(box["comment_id"] for box in changed)
    for cid in dict.fromkeys(str(box["comment_id"]) for box in changed if box["comment_id"]):
        # why: the comment is read again so a hand edit made during the gate is kept
        fresh_body = _read_comment_body(target.adapter, cid)
        if fresh_body is None:
            all_recorded = False
            continue
        synced = sync_checkbox_lines(fresh_body, evaluated, target.earlier.engine_ticks, cid)
        if synced is None:
            all_recorded = False
        elif synced != fresh_body:
            patched = target.adapter.gh(["api", "-X", "PATCH", f"{_COMMENTS_ENDPOINT}/{cid}", "-f", f"body={synced}"])
            if patched.returncode == 0:
                edit_log.comment_bodies_before_edit[cid] = fresh_body
            else:
                all_recorded = False
    return all_recorded


def _definitely_unmet_texts(evaluated: list[dict[str, Any]]) -> list[str]:
    return [b["text"] for b in evaluated if not b["met"] and b["reason"] not in UNVERIFIED_REASONS]


def _sync_resolution_comment(target: _SyncTarget, evaluated: list[dict[str, Any]]) -> bool:
    marker = resolution_marker(target.verdict.pr_number)
    header = resolution_header(target.verdict.pr_number, target.verdict.head_sha, evaluated)
    evidence_marker = resolution_evidence_marker(evaluated, target.earlier)
    rows = [resolution_row(box, target.issue_number) for box in evaluated]
    lines = [header, "", *rows, "", marker]
    if evidence_marker is not None:
        lines.append(evidence_marker)
    body = "\n".join(lines)
    for comment in target.issue_data.get("comments") or []:
        if not isinstance(comment, dict) or marker not in str(comment.get("body") or ""):
            continue
        if str(comment.get("body") or "").strip() == body.strip():
            return True
        if cid := comment_numeric_id(comment):
            patched = target.adapter.gh(["api", "-X", "PATCH", f"{_COMMENTS_ENDPOINT}/{cid}", "-f", f"body={body}"])
            return patched.returncode == 0
        break
    return target.adapter.gh(["issue", "comment", str(target.issue_number), "--body", body]).returncode == 0


def _acceptance_result(issue_number: int, head_sha: str, evaluated: list[dict[str, Any]]) -> dict[str, Any]:
    boxes = [{"text": b["text"], "source": b["source"], "met": b["met"], "reason": b["reason"]} for b in evaluated]
    all_met = all(b["met"] for b in evaluated)
    meta = {"checked": True, "all_met": all_met, "issue_number": issue_number, "head_sha": head_sha}
    result = {**meta, "boxes": boxes, "unmet_boxes": _definitely_unmet_texts(evaluated)}
    unverified = [b for b in evaluated if b["reason"] in UNVERIFIED_REASONS]
    return {**result, **unverified_evidence_fields(unverified)}


def _fetch_issue_data(adapter: GitHubAdapter, issue_number: int) -> dict[str, Any] | None:
    proc = adapter.gh(["issue", "view", str(issue_number), "--json", "body,comments"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    return data if isinstance(data, dict) else None


def _read_pull_request_url(adapter: GitHubAdapter, pr_number: str) -> str | None:
    proc = adapter.gh(["pr", "view", str(pr_number), "--json", "url"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    url = data.get("url") if isinstance(data, dict) else None
    return url.strip() if isinstance(url, str) and url.strip() else None


def _cause_after_rollback(target: _SyncTarget, edit_log: CheckboxEditLog, cause: str) -> str:
    restored = rollback_checkbox_edits(target.adapter, target.issue_number, edit_log)
    return cause if restored else f"{cause} and {ROLLBACK_FAILED_CAUSE}"


def _record_with_section(target: _SyncTarget, evaluated: list[dict[str, Any]], section: str | None) -> str | None:
    edit_log = CheckboxEditLog()
    if engine_write_failure := _write_engine_changes(target, evaluated, section, edit_log):
        return engine_write_failure
    if not _sync_comment_boxes(target, evaluated, edit_log):
        return _cause_after_rollback(target, edit_log, "a comment tick failed")
    if not _sync_resolution_comment(target, evaluated):
        return _cause_after_rollback(target, edit_log, "the resolution comment failed")
    return None


def _with_stale_tick_failure(result: dict[str, Any], failure: str | None) -> dict[str, Any]:
    return result if failure is None else {**result, STALE_TICK_ERROR: failure}


def _record_unverified(target: _SyncTarget, evaluated: list[dict[str, Any]]) -> str | None:
    section = None
    if holds_pull_request_section(str(target.issue_data.get("body") or "")):
        pr_url = _read_pull_request_url(target.adapter, target.verdict.pr_number)
        if pr_url is not None:
            section = pull_request_section(pr_url, target.verdict.head_sha, target.issue_number, evaluated)
    return _record_with_section(target, evaluated, section)


def _record_until_first_failure(target: _SyncTarget, evaluated: list[dict[str, Any]]) -> str | None:
    pr_url = _read_pull_request_url(target.adapter, target.verdict.pr_number)
    if pr_url is None:
        return "the pull request URL read failed"
    section = pull_request_section(pr_url, target.verdict.head_sha, target.issue_number, evaluated)
    return _record_with_section(target, evaluated, section)


def _record_verified(target: _SyncTarget, evaluated: list[dict[str, Any]]) -> dict[str, Any]:
    result = _acceptance_result(target.issue_number, target.verdict.head_sha, evaluated)
    failed_record = _record_until_first_failure(target, evaluated)
    if failed_record is not None:
        return acceptance_record_failed_result(result, failed_record)
    return {**result, "verified": True, "summary": acceptance_summary(evaluated)}


def _clear_earlier_section(target: _SyncTarget, evaluated: list[dict[str, Any]]) -> str | None:
    has_stale_tick = any(is_stale_engine_tick(box, target.earlier.engine_ticks) for box in evaluated)
    if holds_pull_request_section(str(target.issue_data.get("body") or "")) or has_stale_tick:
        # why: a section or tick left by an earlier run would keep naming criteria as met that this head does not prove
        return _record_unverified(target, evaluated)
    return None


def _record_evaluated(target: _SyncTarget, evaluated: list[dict[str, Any]]) -> dict[str, Any]:
    if any(box["reason"] in UNVERIFIED_REASONS for box in evaluated):
        failure = _record_unverified(target, evaluated)
        result = _acceptance_result(target.issue_number, target.verdict.head_sha, evaluated)
        return _with_stale_tick_failure(result, failure)
    return _record_verified(target, evaluated)


def _evaluate_issue(
    adapter: GitHubAdapter, context: FlowContext, verdict: TerminalVerdict, issue_number: int
) -> _EvaluatedIssue | dict[str, Any]:
    issue_data = _fetch_issue_data(adapter, issue_number)
    if issue_data is None:
        return issue_not_fetched_result(issue_number, verdict.head_sha)
    listed_intent = intent_criteria(context)
    # why: a ticked box no earlier resolution comment reported met was ticked by a person and keeps its tick
    earlier = read_earlier_reports(issue_data, verdict.pr_number, listed_intent)
    target = _SyncTarget(adapter, issue_number, issue_data, verdict, earlier)
    raw_boxes = [box for box in collect_issue_boxes(issue_data) if not is_superseded(str(box["text"]))]
    if not raw_boxes:
        failure = _clear_earlier_section(target, [])
        return _with_stale_tick_failure(criteria_not_parsed_result(issue_number, verdict.head_sha), failure)
    changed_paths = read_head_changed_paths(adapter.gh, verdict.pr_number, adapter.repo_dir)
    if isinstance(changed_paths, str):
        return changed_paths_not_read_result(issue_number, verdict.head_sha, changed_paths)
    reviewed_base = str(review_consensus(context).get("base_branch") or context.target_branch)
    attested, unconfirmed = issue_attestations(issue_data, verdict.pr_number, partial(pull_request_is_merged, adapter))
    asked = asked_texts(context, issue_data, attested)
    recorded = recorded_verdicts(context, adapter.repo_dir, verdict.head_sha, asked)
    evidence = PullRequestEvidence(
        changed_paths=tuple(changed_paths),
        ci_green=_is_ci_green(verdict),
        intent_criteria=listed_intent,
        attested_criteria=attested,
        unconfirmed_attestations=unconfirmed,
        recorded=recorded.by_criterion,
        path_exists_at_head=partial(exists_at_head, adapter.repo_dir, verdict.head_sha),
        file_exists_at_head=partial(file_exists_at_head, adapter.repo_dir, verdict.head_sha),
        tracked_paths_at_head=partial(tracked_paths_at_head, adapter.repo_dir, verdict.head_sha),
        test_exists_at_head=partial(test_exists_at_head, adapter.repo_dir, verdict.head_sha),
        cited_test_exists=partial(cited_test_exists, adapter.repo_dir, reviewed_base, verdict.head_sha),
        bare_test_nodes=partial(bare_test_nodes, adapter.repo_dir, reviewed_base, verdict.head_sha),
        slice_card_delivers=partial(slice_card_delivers, adapter),
        # why: GitHub's changed paths already name deleted files, so an unreadable git diff hides only rename sources
        deleted_or_renamed_paths=deleted_or_renamed_at_head(adapter.repo_dir, reviewed_base, verdict.head_sha) or (),
        is_code_name=partial(resolves_to_source_code_name, adapter.repo_dir, verdict.head_sha),
    )
    return _EvaluatedIssue(target, evaluate_boxes(raw_boxes, evidence, earlier.met), recorded.missing_cause)


def verify_and_sync_acceptance(
    adapter: GitHubAdapter, context: FlowContext, verdict: TerminalVerdict
) -> dict[str, Any]:
    issue_number = resolve_issue_number(context)
    if context.dry_run or not verdict.ready or issue_number is None:
        return {"checked": False, "all_met": True, "boxes": []}
    issue = _evaluate_issue(adapter, context, verdict, issue_number)
    if isinstance(issue, dict):
        return issue
    if issue.record_missing_cause is not None:
        failure = _clear_earlier_section(issue.target, issue.boxes)
        unjudged = [box["text"] for box in issue.boxes if box["reason"] in UNVERIFIED_REASONS]
        result = record_missing_result(issue_number, verdict.head_sha, issue.record_missing_cause, unjudged)
        return _with_stale_tick_failure(result, failure)
    return _record_evaluated(issue.target, issue.boxes)


def clear_stale_acceptance(adapter: GitHubAdapter, context: FlowContext, pr_number: str) -> str | None:
    issue_number = resolve_issue_number(context)
    if context.dry_run or issue_number is None or not adapter.available:
        return None
    view = _view_pull_request(adapter, pr_number)
    if view is None:
        return "the pull request could not be read"
    if str(view.get("state") or "").upper() == "MERGED":
        return None
    raw_checks = _fetch_raw_checks(adapter, pr_number)
    ci = None if raw_checks is None else summarise_ci_checks(raw_checks)
    issue = _evaluate_issue(adapter, context, replace(_observed_from_view(view), ci=ci), issue_number)
    if isinstance(issue, dict):
        has_no_criteria = issue["error"] == ACCEPTANCE_CRITERIA_NOT_PARSED
        return issue.get(STALE_TICK_ERROR) if has_no_criteria else str(issue.get("cause") or issue["error"])
    return _clear_earlier_section(issue.target, issue.boxes)


def reported_stale_tick_error(failure: str | None) -> dict[str, str]:
    if failure is None:
        return {}
    cause = redact_agent_secrets(failure)
    print(f"WARNING: stale acceptance ticks were not removed: {cause}", file=sys.stderr)
    return {STALE_TICK_ERROR: cause}
