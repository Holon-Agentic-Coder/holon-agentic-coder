from __future__ import annotations

import re
from dataclasses import replace
from functools import partial
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_acceptance_failure import (
    acceptance_record_failed_result,
    changed_paths_not_read_result,
    issue_not_fetched_result,
    unverified_evidence_fields,
)
from sandbox_executor.cli.commands._flow_terminal_attestation import (
    attestations,
    is_engine_comment,
    resolution_header,
    resolution_marker,
    resolution_row,
)
from sandbox_executor.cli.commands._flow_terminal_evidence import (
    UNVERIFIED_REASONS,
    PullRequestEvidence,
    criterion_verdict,
    is_superseded,
    needs_full_patch,
)
from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict
from sandbox_executor.cli.commands._flow_terminal_pr_section import (
    CHECKBOX_RE,
    FENCE_RE,
    acceptance_summary,
    holds_pull_request_section,
    place_pull_request_section,
    pull_request_section,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.pr_body_limit import file_list_within_body_limit
from sandbox_executor.flow.pr_changed_files import (
    PullRequestPatch,
    read_head_changed_paths,
    read_pull_request_patch,
)

_CLOSING_ISSUE_NUM_RE = re.compile(r"#?(\d+)\s*$")
_ISSUE_COMMENT_URL_RE = re.compile(r"issuecomment-(\d+)")
_COMMENTS_ENDPOINT = "repos/{owner}/{repo}/issues/comments"
_CLOSING_KEYWORDS = r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)"
_NOTHING_TO_REWRITE = "nothing_to_rewrite"
_REWRITTEN = "rewritten"
_REWRITE_FAILED = "rewrite_failed"


def _resolve_issue_number(context: FlowContext) -> int | None:
    for raw in (context.closing_issue, context.intent_data.get("work_item")):
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
        if isinstance(raw, str) and (m := _CLOSING_ISSUE_NUM_RE.search(raw.strip())) and (val := int(m.group(1))) > 0:
            return val
    return None


def _is_ci_green(verdict: TerminalVerdict) -> bool:
    if isinstance(ci_green := getattr(verdict, "ci_green", None), bool):
        return ci_green
    ci = verdict.ci
    return isinstance(ci, dict) and ci.get("failed") == 0 and ci.get("pending") == 0 and int(ci.get("total") or 0) > 0


def _comment_numeric_id(comment: dict[str, Any]) -> str | None:
    for key in ("databaseId", "id"):
        value = comment.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return str(value)
        if isinstance(value, str) and value.isdecimal() and int(value) > 0:
            return value
    url = comment.get("url")
    match = _ISSUE_COMMENT_URL_RE.search(url) if isinstance(url, str) else None
    return match.group(1) if match else None


def _parse_checkboxes(markdown: str, source: str, comment_id: str | None) -> list[dict[str, Any]]:
    boxes: list[dict[str, Any]] = []
    in_fence = False
    for idx, line in enumerate(markdown.splitlines()):
        if FENCE_RE.match(line):
            in_fence = not in_fence
        elif not in_fence and (m := CHECKBOX_RE.match(line)):
            row = {"source": source, "comment_id": comment_id, "line_index": idx}
            boxes.append({**row, "checked": m.group(2).lower() == "x", "text": m.group(4).strip()})
    return boxes


def _collect_issue_boxes(issue_data: dict[str, Any]) -> list[dict[str, Any]]:
    boxes = _parse_checkboxes(str(issue_data.get("body") or ""), "body", None)
    for comment in issue_data.get("comments") or []:
        if isinstance(comment, dict) and not is_engine_comment(body := str(comment.get("body") or "")):
            boxes.extend(_parse_checkboxes(body, "comment", _comment_numeric_id(comment)))
    return boxes


def _intent_criteria(context: FlowContext) -> tuple[str, ...]:
    listed = context.intent_data.get("acceptance_criteria")
    if not isinstance(listed, list) or not all(isinstance(criterion, str) for criterion in listed):
        return ()
    return tuple(listed)


def _pull_request_is_merged(adapter: GitHubAdapter, pr_number: str) -> bool | None:
    proc = adapter.gh(["pr", "view", str(pr_number), "--json", "state"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    state = data.get("state") if isinstance(data, dict) else None
    return state == "MERGED" if isinstance(state, str) and state else None


def _issue_attestations(
    adapter: GitHubAdapter, issue_data: dict[str, Any], verdict: TerminalVerdict, raw_boxes: list[dict[str, Any]]
) -> tuple[frozenset[str], frozenset[str]]:
    ticked_texts = [str(box["text"]) for box in raw_boxes if box["checked"]]
    bodies = [str(c.get("body") or "") for c in issue_data.get("comments") or [] if isinstance(c, dict)]
    return attestations(ticked_texts, bodies, verdict.pr_number, partial(_pull_request_is_merged, adapter))


def _tick_markdown_lines(markdown: str, line_indices: set[int]) -> str:
    lines = markdown.splitlines(keepends=True)
    for index in line_indices:
        if 0 <= index < len(lines):
            lines[index] = lines[index].replace("[ ]", "[x]", 1)
    return "".join(lines)


def _ticked_issue_body(issue_data: dict[str, Any], evaluated: list[dict[str, Any]]) -> str:
    body_idx = {b["line_index"] for b in evaluated if b["source"] == "body" and not b["was_checked"] and b["met"]}
    return _tick_markdown_lines(str(issue_data.get("body") or ""), body_idx)


def _write_issue_body(adapter: GitHubAdapter, issue_number: int, issue_data: dict[str, Any], body: str) -> bool:
    if body == str(issue_data.get("body") or ""):
        return True
    return adapter.gh(["issue", "edit", str(issue_number), "--body", body]).returncode == 0


def _tick_comment_boxes(adapter: GitHubAdapter, issue_data: dict[str, Any], evaluated: list[dict[str, Any]]) -> bool:
    newly_met = [b for b in evaluated if b["source"] == "comment" and not b["was_checked"] and b["met"]]
    all_recorded = all(box["comment_id"] for box in newly_met)
    line_indices: dict[str, set[int]] = {}
    for box in newly_met:
        if box["comment_id"]:
            line_indices.setdefault(box["comment_id"], set()).add(box["line_index"])
    for comment in issue_data.get("comments") or []:
        cid = _comment_numeric_id(comment) if isinstance(comment, dict) else None
        if cid and cid in line_indices:
            ticked = _tick_markdown_lines(str(comment.get("body") or ""), line_indices[cid])
            patched = adapter.gh(["api", "-X", "PATCH", f"{_COMMENTS_ENDPOINT}/{cid}", "-f", f"body={ticked}"])
            all_recorded = all_recorded and patched.returncode == 0
    return all_recorded


def _definitely_unmet_texts(evaluated: list[dict[str, Any]]) -> list[str]:
    return [b["text"] for b in evaluated if not b["met"] and b["reason"] not in UNVERIFIED_REASONS]


def _sync_resolution_comment(
    adapter: GitHubAdapter,
    issue_number: int,
    issue_data: dict[str, Any],
    verdict: TerminalVerdict,
    evaluated: list[dict[str, Any]],
) -> bool:
    marker = resolution_marker(verdict.pr_number)
    header = resolution_header(verdict.pr_number, verdict.head_sha, evaluated)
    body = "\n".join([header, "", *map(resolution_row, evaluated), "", marker])
    for comment in issue_data.get("comments") or []:
        if not isinstance(comment, dict) or marker not in str(comment.get("body") or ""):
            continue
        if str(comment.get("body") or "").strip() == body.strip():
            return True
        if cid := _comment_numeric_id(comment):
            patched = adapter.gh(["api", "-X", "PATCH", f"{_COMMENTS_ENDPOINT}/{cid}", "-f", f"body={body}"])
            return patched.returncode == 0
        break
    return adapter.gh(["issue", "comment", str(issue_number), "--body", body]).returncode == 0


def _rewrite_closing_to_refs(adapter: GitHubAdapter, pr_number: str, issue_number: int) -> str:
    proc = adapter.gh(["pr", "view", str(pr_number), "--json", "body"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    if not isinstance(data, dict):
        return _REWRITE_FAILED
    body = str(data.get("body") or "")
    updated = re.sub(rf"\b{_CLOSING_KEYWORDS}\s+#{issue_number}\b", f"Refs #{issue_number}", body, flags=re.IGNORECASE)
    if updated == body:
        return _NOTHING_TO_REWRITE
    bounded = file_list_within_body_limit(updated)
    edited = adapter.gh(["pr", "edit", str(pr_number), "--body", bounded])
    return _REWRITTEN if edited.returncode == 0 else _REWRITE_FAILED


def _acceptance_result(
    issue_number: int, head_sha: str, evaluated: list[dict[str, Any]], unread_reason: str | None
) -> dict[str, Any]:
    boxes = [{"text": b["text"], "source": b["source"], "met": b["met"], "reason": b["reason"]} for b in evaluated]
    all_met = all(b["met"] for b in evaluated)
    meta = {"checked": True, "all_met": all_met, "issue_number": issue_number, "head_sha": head_sha}
    result = {**meta, "boxes": boxes, "unmet_boxes": _definitely_unmet_texts(evaluated)}
    unverified = [b for b in evaluated if b["reason"] in UNVERIFIED_REASONS]
    return {**result, **unverified_evidence_fields(unverified, unread_reason)}


def _fetch_issue_data(adapter: GitHubAdapter, issue_number: int) -> dict[str, Any] | None:
    proc = adapter.gh(["issue", "view", str(issue_number), "--json", "body,comments"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    return data if isinstance(data, dict) else None


def _read_pull_request_url(adapter: GitHubAdapter, pr_number: str) -> str | None:
    proc = adapter.gh(["pr", "view", str(pr_number), "--json", "url"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    url = data.get("url") if isinstance(data, dict) else None
    return url.strip() if isinstance(url, str) and url.strip() else None


def _evaluate_all_boxes(raw_boxes: list[dict[str, Any]], evidence: PullRequestEvidence) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for box in raw_boxes:
        met, reason = criterion_verdict(str(box["text"]), box["checked"], evidence)
        results.append({**box, "was_checked": box["checked"], "met": met, "reason": reason})
    return results


def _record_unverified(
    adapter: GitHubAdapter,
    issue_number: int,
    issue_data: dict[str, Any],
    verdict: TerminalVerdict,
    evaluated: list[dict[str, Any]],
) -> None:
    _write_issue_body(adapter, issue_number, issue_data, _ticked_issue_body(issue_data, evaluated))
    _tick_comment_boxes(adapter, issue_data, evaluated)
    _sync_resolution_comment(adapter, issue_number, issue_data, verdict, evaluated)
    if _definitely_unmet_texts(evaluated):
        _rewrite_closing_to_refs(adapter, verdict.pr_number, issue_number)


def _record_until_first_failure(
    adapter: GitHubAdapter,
    issue_number: int,
    issue_data: dict[str, Any],
    verdict: TerminalVerdict,
    evaluated: list[dict[str, Any]],
) -> str | None:
    pr_url = _read_pull_request_url(adapter, verdict.pr_number)
    if pr_url is None:
        return "the pull request URL read"
    section = pull_request_section(pr_url, verdict.head_sha, issue_number, evaluated)
    body_with_section = place_pull_request_section(_ticked_issue_body(issue_data, evaluated), section)
    if not _write_issue_body(adapter, issue_number, issue_data, body_with_section):
        return "the issue body edit"
    if not _tick_comment_boxes(adapter, issue_data, evaluated):
        return "a comment tick"
    if not _sync_resolution_comment(adapter, issue_number, issue_data, verdict, evaluated):
        return "the resolution comment"
    closing_keyword_stays = bool(_definitely_unmet_texts(evaluated)) and (
        _rewrite_closing_to_refs(adapter, verdict.pr_number, issue_number) == _REWRITE_FAILED
    )
    return "the pull request body rewrite" if closing_keyword_stays else None


def _record_verified(
    adapter: GitHubAdapter,
    issue_number: int,
    issue_data: dict[str, Any],
    verdict: TerminalVerdict,
    evaluated: list[dict[str, Any]],
) -> dict[str, Any]:
    result = _acceptance_result(issue_number, verdict.head_sha, evaluated, None)
    failed_record = _record_until_first_failure(adapter, issue_number, issue_data, verdict, evaluated)
    if failed_record is not None:
        return acceptance_record_failed_result(result, failed_record)
    return {**result, "verified": True, "summary": acceptance_summary(evaluated)}


def _record_without_criteria(
    adapter: GitHubAdapter, issue_number: int, issue_data: dict[str, Any], verdict: TerminalVerdict
) -> dict[str, Any]:
    if holds_pull_request_section(str(issue_data.get("body") or "")):
        # why: a section left by an earlier run would keep naming criteria that are no longer counted
        return _record_verified(adapter, issue_number, issue_data, verdict, [])
    return {**_acceptance_result(issue_number, verdict.head_sha, [], None), "verified": True}


def verify_and_sync_acceptance(
    adapter: GitHubAdapter, context: FlowContext, verdict: TerminalVerdict
) -> dict[str, Any]:
    issue_number = _resolve_issue_number(context)
    if context.dry_run or not verdict.ready or issue_number is None:
        return {"checked": False, "all_met": True, "boxes": []}
    issue_data = _fetch_issue_data(adapter, issue_number)
    if issue_data is None:
        return issue_not_fetched_result(issue_number, verdict.head_sha)
    raw_boxes = [box for box in _collect_issue_boxes(issue_data) if not is_superseded(str(box["text"]))]
    if not raw_boxes:
        return _record_without_criteria(adapter, issue_number, issue_data, verdict)
    changed_paths = read_head_changed_paths(adapter.gh, verdict.pr_number, adapter.repo_dir)
    if isinstance(changed_paths, str):
        return changed_paths_not_read_result(issue_number, verdict.head_sha, changed_paths)
    attested, unconfirmed = _issue_attestations(adapter, issue_data, verdict, raw_boxes)
    evidence = PullRequestEvidence(
        changed_paths=tuple(changed_paths),
        patch=PullRequestPatch(""),
        ci_green=_is_ci_green(verdict),
        intent_criteria=_intent_criteria(context),
        attested_criteria=attested,
        unconfirmed_attestations=unconfirmed,
    )
    if needs_full_patch(((str(box["text"]), box["checked"]) for box in raw_boxes), evidence):
        evidence = replace(evidence, patch=read_pull_request_patch(adapter.gh, verdict.pr_number, adapter.repo_dir))
    evaluated = _evaluate_all_boxes(raw_boxes, evidence)
    if any(box["reason"] in UNVERIFIED_REASONS for box in evaluated):
        _record_unverified(adapter, issue_number, issue_data, verdict, evaluated)
        return _acceptance_result(issue_number, verdict.head_sha, evaluated, evidence.patch.unread_reason)
    return _record_verified(adapter, issue_number, issue_data, verdict, evaluated)
