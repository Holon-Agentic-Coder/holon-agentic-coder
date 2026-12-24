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
from sandbox_executor.cli.commands._flow_terminal_closing import comment_numeric_id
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
from sandbox_executor.flow.pr_changed_files import (
    PullRequestPatch,
    read_head_changed_paths,
    read_pull_request_patch,
)

_CLOSING_ISSUE_NUM_RE = re.compile(r"#?(\d+)\s*$")
_COMMENTS_ENDPOINT = "repos/{owner}/{repo}/issues/comments"


def resolve_issue_number(context: FlowContext) -> int | None:
    for raw in (context.closing_issue, context.intent_data.get("work_item")):
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
        if isinstance(raw, str) and (m := _CLOSING_ISSUE_NUM_RE.search(raw.strip())) and (val := int(m.group(1))) > 0:
            return val
    return None


# why: _flow_terminal_card_move still imports the old private name.
_resolve_issue_number = resolve_issue_number


def _is_ci_green(verdict: TerminalVerdict) -> bool:
    if isinstance(ci_green := getattr(verdict, "ci_green", None), bool):
        return ci_green
    ci = verdict.ci
    return isinstance(ci, dict) and ci.get("failed") == 0 and ci.get("pending") == 0 and int(ci.get("total") or 0) > 0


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
            boxes.extend(_parse_checkboxes(body, "comment", comment_numeric_id(comment)))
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


def _ticked_by_criterion_line(
    fresh_body: str, evaluated: list[dict[str, Any]], comment_id: str | None = None
) -> str | None:
    source = "body" if comment_id is None else "comment"
    newly_met = [
        b["text"]
        for b in evaluated
        if b["source"] == source and b["comment_id"] == comment_id and not b["was_checked"] and b["met"]
    ]
    unticked = [box for box in _parse_checkboxes(fresh_body, source, comment_id) if not box["checked"]]
    ticked_lines: set[int] = set()
    for text in newly_met:
        matching = (box["line_index"] for box in unticked if box["text"] == text)
        line_index = next((index for index in matching if index not in ticked_lines), None)
        if line_index is None:
            return None
        ticked_lines.add(line_index)
    return _tick_markdown_lines(fresh_body, ticked_lines)


def _write_engine_changes(
    adapter: GitHubAdapter, issue_number: int, evaluated: list[dict[str, Any]], section: str | None
) -> str | None:
    proc = adapter.gh(["issue", "view", str(issue_number), "--json", "body"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    if not isinstance(data, dict):
        return "the issue body re-read failed"
    fresh_body = str(data.get("body") or "")
    ticked_body = _ticked_by_criterion_line(fresh_body, evaluated)
    if ticked_body is None:
        return "the issue body changed during the gate"
    written_body = ticked_body if section is None else place_pull_request_section(ticked_body, section)
    if written_body == fresh_body:
        return None
    edited = adapter.gh(["issue", "edit", str(issue_number), "--body", written_body])
    return None if edited.returncode == 0 else "the issue body edit failed"


def _read_comment_body(adapter: GitHubAdapter, comment_id: str) -> str | None:
    proc = adapter.gh(["api", f"{_COMMENTS_ENDPOINT}/{comment_id}"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    return str(data.get("body") or "") if isinstance(data, dict) else None


def _tick_comment_boxes(adapter: GitHubAdapter, evaluated: list[dict[str, Any]]) -> bool:
    newly_met = [b for b in evaluated if b["source"] == "comment" and not b["was_checked"] and b["met"]]
    all_recorded = all(box["comment_id"] for box in newly_met)
    for cid in dict.fromkeys(box["comment_id"] for box in newly_met if box["comment_id"]):
        # why: the comment is read again so a hand edit made during the gate is kept
        fresh_body = _read_comment_body(adapter, cid)
        ticked = None if fresh_body is None else _ticked_by_criterion_line(fresh_body, evaluated, cid)
        if ticked is None:
            all_recorded = False
        elif ticked != fresh_body:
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
        if cid := comment_numeric_id(comment):
            patched = adapter.gh(["api", "-X", "PATCH", f"{_COMMENTS_ENDPOINT}/{cid}", "-f", f"body={body}"])
            return patched.returncode == 0
        break
    return adapter.gh(["issue", "comment", str(issue_number), "--body", body]).returncode == 0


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
    section = None
    if holds_pull_request_section(str(issue_data.get("body") or "")):
        pr_url = _read_pull_request_url(adapter, verdict.pr_number)
        section = None if pr_url is None else pull_request_section(pr_url, verdict.head_sha, issue_number, evaluated)
    _write_engine_changes(adapter, issue_number, evaluated, section)
    _tick_comment_boxes(adapter, evaluated)
    _sync_resolution_comment(adapter, issue_number, issue_data, verdict, evaluated)


def _record_until_first_failure(
    adapter: GitHubAdapter,
    issue_number: int,
    issue_data: dict[str, Any],
    verdict: TerminalVerdict,
    evaluated: list[dict[str, Any]],
) -> str | None:
    pr_url = _read_pull_request_url(adapter, verdict.pr_number)
    if pr_url is None:
        return "the pull request URL read failed"
    section = pull_request_section(pr_url, verdict.head_sha, issue_number, evaluated)
    if engine_write_failure := _write_engine_changes(adapter, issue_number, evaluated, section):
        return engine_write_failure
    if not _tick_comment_boxes(adapter, evaluated):
        return "a comment tick failed"
    if not _sync_resolution_comment(adapter, issue_number, issue_data, verdict, evaluated):
        return "the resolution comment failed"
    return None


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
    issue_number = resolve_issue_number(context)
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
