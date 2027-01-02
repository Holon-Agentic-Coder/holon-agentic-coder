from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_acceptance_failure import (
    acceptance_record_failed_result,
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
)
from sandbox_executor.cli.commands._flow_terminal_gate import (
    TerminalVerdict,
)
from sandbox_executor.cli.commands._flow_terminal_pr_section import (
    acceptance_summary,
    holds_pull_request_section,
    place_pull_request_section,
    pull_request_section,
    without_pull_request_section,
)
from sandbox_executor.cli.commands._flow_terminal_untick import (
    CheckboxEditLog,
    is_stale_engine_tick,
    rollback_checkbox_edits,
    sync_checkbox_lines,
)
from sandbox_executor.flow.criterion_evidence import EarlierReports
from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.flow.issue_criteria import (
    comment_numeric_id,
)

_COMMENTS_ENDPOINT = "repos/{owner}/{repo}/issues/comments"
STALE_TICK_ERROR = "stale_tick_error"
ROLLBACK_FAILED_CAUSE = "the checkbox rollback failed"


@dataclass(frozen=True)
class SyncTarget:
    adapter: GitHubAdapter
    issue_number: int
    issue_data: dict[str, Any]
    verdict: TerminalVerdict
    earlier: EarlierReports


def _write_engine_changes(
    target: SyncTarget, evaluated: list[dict[str, Any]], section: str | None, edit_log: CheckboxEditLog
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


def _sync_comment_boxes(target: SyncTarget, evaluated: list[dict[str, Any]], edit_log: CheckboxEditLog) -> bool:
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


def _sync_resolution_comment(target: SyncTarget, evaluated: list[dict[str, Any]]) -> bool:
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


def _read_pull_request_url(adapter: GitHubAdapter, pr_number: str) -> str | None:
    proc = adapter.gh(["pr", "view", str(pr_number), "--json", "url"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    url = data.get("url") if isinstance(data, dict) else None
    return url.strip() if isinstance(url, str) and url.strip() else None


def _cause_after_rollback(target: SyncTarget, edit_log: CheckboxEditLog, cause: str) -> str:
    restored = rollback_checkbox_edits(target.adapter, target.issue_number, edit_log)
    return cause if restored else f"{cause} and {ROLLBACK_FAILED_CAUSE}"


def _record_with_section(target: SyncTarget, evaluated: list[dict[str, Any]], section: str | None) -> str | None:
    edit_log = CheckboxEditLog()
    if engine_write_failure := _write_engine_changes(target, evaluated, section, edit_log):
        return engine_write_failure
    if not _sync_comment_boxes(target, evaluated, edit_log):
        return _cause_after_rollback(target, edit_log, "a comment tick failed")
    if not _sync_resolution_comment(target, evaluated):
        return _cause_after_rollback(target, edit_log, "the resolution comment failed")
    return None


def with_stale_tick_failure(result: dict[str, Any], failure: str | None) -> dict[str, Any]:
    if failure is None:
        return result
    return {**result, STALE_TICK_ERROR: failure, "write_failed": True}


def remove_earlier_section(adapter: GitHubAdapter, issue_number: int, issue_body: str) -> str | None:
    if not holds_pull_request_section(issue_body):
        return None
    proc = adapter.gh(["issue", "view", str(issue_number), "--json", "body"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    if not isinstance(data, dict):
        return "the issue body re-read failed"
    fresh_body = str(data.get("body") or "")
    stripped = without_pull_request_section(fresh_body)
    if stripped == fresh_body:
        return None
    edited = adapter.gh(["issue", "edit", str(issue_number), "--body", stripped])
    return None if edited.returncode == 0 else "the issue body edit failed"


def _url_read_failure_after_section_removal(target: SyncTarget) -> str:
    issue_body = str(target.issue_data.get("body") or "")
    removal_failure = remove_earlier_section(target.adapter, target.issue_number, issue_body)
    cause = "the pull request URL read failed"
    return f"{cause}; {removal_failure}" if removal_failure else cause


def _record_unverified(target: SyncTarget, evaluated: list[dict[str, Any]]) -> str | None:
    section = None
    if holds_pull_request_section(str(target.issue_data.get("body") or "")):
        pr_url = _read_pull_request_url(target.adapter, target.verdict.pr_number)
        if pr_url is None:
            return _url_read_failure_after_section_removal(target)
        section = pull_request_section(pr_url, target.verdict.head_sha, target.issue_number, evaluated)
    return _record_with_section(target, evaluated, section)


def _record_until_first_failure(target: SyncTarget, evaluated: list[dict[str, Any]]) -> str | None:
    pr_url = _read_pull_request_url(target.adapter, target.verdict.pr_number)
    if pr_url is None:
        return _url_read_failure_after_section_removal(target)
    section = pull_request_section(pr_url, target.verdict.head_sha, target.issue_number, evaluated)
    return _record_with_section(target, evaluated, section)


def _record_verified(target: SyncTarget, evaluated: list[dict[str, Any]]) -> dict[str, Any]:
    result = _acceptance_result(target.issue_number, target.verdict.head_sha, evaluated)
    failed_record = _record_until_first_failure(target, evaluated)
    if failed_record is not None:
        return acceptance_record_failed_result(result, failed_record)
    return {**result, "verified": True, "summary": acceptance_summary(evaluated)}


def clear_earlier_section(target: SyncTarget, evaluated: list[dict[str, Any]]) -> str | None:
    has_stale_tick = any(is_stale_engine_tick(box, target.earlier.engine_ticks) for box in evaluated)
    if holds_pull_request_section(str(target.issue_data.get("body") or "")) or has_stale_tick:
        # why: a section or tick left by an earlier run would keep naming criteria as met that this head does not prove
        return _record_unverified(target, evaluated)
    return None


def record_evaluated(target: SyncTarget, evaluated: list[dict[str, Any]]) -> dict[str, Any]:
    if any(box["reason"] in UNVERIFIED_REASONS for box in evaluated):
        failure = _record_unverified(target, evaluated)
        result = _acceptance_result(target.issue_number, target.verdict.head_sha, evaluated)
        return with_stale_tick_failure(result, failure)
    return _record_verified(target, evaluated)
