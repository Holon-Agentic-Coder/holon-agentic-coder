from __future__ import annotations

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
    UNTICKED_WITHOUT_NEW_EVIDENCE_REASON,
    earlier_met_rows,
    repeats_earlier_met_report,
    resolution_evidence_marker,
    resolution_header,
    resolution_marker,
    resolution_row,
)
from sandbox_executor.cli.commands._flow_terminal_evidence import (
    UNVERIFIED_REASONS,
    PullRequestEvidence,
    cited_evidence,
    criterion_verdict,
)
from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict
from sandbox_executor.cli.commands._flow_terminal_pr_section import (
    acceptance_summary,
    holds_pull_request_section,
    place_pull_request_section,
    pull_request_section,
)
from sandbox_executor.cli.commands._flow_terminal_record import (
    asked_texts,
    deleted_or_renamed_at_head,
    exists_at_head,
    recorded_verdicts,
    resolves_to_source_code_name,
    slice_card_delivers,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.flow.issue_criteria import (
    collect_issue_boxes,
    comment_numeric_id,
    intent_criteria,
    is_superseded,
    issue_attestations,
    normalised_criterion,
    parse_checkboxes,
    pull_request_is_merged,
    resolve_issue_number,
)
from sandbox_executor.flow.pr_changed_files import read_head_changed_paths

_COMMENTS_ENDPOINT = "repos/{owner}/{repo}/issues/comments"


# why: _flow_terminal_card_move still imports the old private name.
_resolve_issue_number = resolve_issue_number


def _is_ci_green(verdict: TerminalVerdict) -> bool:
    if isinstance(ci_green := getattr(verdict, "ci_green", None), bool):
        return ci_green
    ci = verdict.ci
    return isinstance(ci, dict) and ci.get("failed") == 0 and ci.get("pending") == 0 and int(ci.get("total") or 0) > 0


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
    unticked = [box for box in parse_checkboxes(fresh_body, source, comment_id) if not box["checked"]]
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
    evidence_marker = resolution_evidence_marker(evaluated)
    lines = [header, "", *map(resolution_row, evaluated), "", marker]
    if evidence_marker is not None:
        lines.append(evidence_marker)
    body = "\n".join(lines)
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


def _earlier_resolution_body(issue_data: dict[str, Any], pr_number: str) -> str:
    marker = resolution_marker(pr_number)
    bodies = (str(c.get("body") or "") for c in issue_data.get("comments") or [] if isinstance(c, dict))
    return next((body for body in bodies if marker in body), "")


def _evaluate_all_boxes(
    raw_boxes: list[dict[str, Any]], evidence: PullRequestEvidence, earlier_met: dict[str, list[str]]
) -> list[dict[str, Any]]:
    changed_set = {path.removeprefix("./") for path in evidence.changed_paths}
    results: list[dict[str, Any]] = []
    for box in raw_boxes:
        text = str(box["text"])
        met, reason = criterion_verdict(text, box["checked"], evidence)
        cited = cited_evidence(text, evidence) if met else ()
        held: dict[str, Any] = {}
        if (
            met
            and not box["checked"]
            and repeats_earlier_met_report(
                text,
                cited,
                earlier_met,
                path_exists_at_head=lambda path: path in changed_set or evidence.path_exists_at_head(path),
            )
        ):
            met, reason = False, UNTICKED_WITHOUT_NEW_EVIDENCE_REASON
            held = {"held_evidence": tuple(earlier_met[normalised_criterion(text)])}
        results.append({**box, "was_checked": box["checked"], "met": met, "reason": reason, "evidence": cited, **held})
    return results


def _record_unverified(
    adapter: GitHubAdapter,
    issue_number: int,
    issue_data: dict[str, Any],
    verdict: TerminalVerdict,
    evaluated: list[dict[str, Any]],
) -> str | None:
    section = None
    if holds_pull_request_section(str(issue_data.get("body") or "")):
        pr_url = _read_pull_request_url(adapter, verdict.pr_number)
        if pr_url is None:
            return "the pull request URL read failed"
        section = pull_request_section(pr_url, verdict.head_sha, issue_number, evaluated)
    if engine_write_failure := _write_engine_changes(adapter, issue_number, evaluated, section):
        return engine_write_failure
    # why: a met row for a box whose tick failed would hold that box on the next run
    if not _tick_comment_boxes(adapter, evaluated):
        return "a comment tick failed"
    if not _sync_resolution_comment(adapter, issue_number, issue_data, verdict, evaluated):
        return "the resolution comment failed"
    return None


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
    result = _acceptance_result(issue_number, verdict.head_sha, evaluated)
    failed_record = _record_until_first_failure(adapter, issue_number, issue_data, verdict, evaluated)
    if failed_record is not None:
        return acceptance_record_failed_result(result, failed_record)
    return {**result, "verified": True, "summary": acceptance_summary(evaluated)}


def _clear_earlier_section(
    adapter: GitHubAdapter,
    issue_number: int,
    issue_data: dict[str, Any],
    verdict: TerminalVerdict,
    evaluated: list[dict[str, Any]],
) -> str | None:
    if holds_pull_request_section(str(issue_data.get("body") or "")):
        # why: a section left by an earlier run would keep naming criteria as met that this head does not prove
        return _record_unverified(adapter, issue_number, issue_data, verdict, evaluated)
    return None


def _with_record_failure(result: dict[str, Any], failed_record: str | None) -> dict[str, Any]:
    return result if failed_record is None else acceptance_record_failed_result(result, failed_record)


def _record_evaluated(
    adapter: GitHubAdapter,
    issue_number: int,
    issue_data: dict[str, Any],
    verdict: TerminalVerdict,
    evaluated: list[dict[str, Any]],
) -> dict[str, Any]:
    if any(box["reason"] in UNVERIFIED_REASONS for box in evaluated):
        failed_record = _record_unverified(adapter, issue_number, issue_data, verdict, evaluated)
        return _with_record_failure(_acceptance_result(issue_number, verdict.head_sha, evaluated), failed_record)
    return _record_verified(adapter, issue_number, issue_data, verdict, evaluated)


def verify_and_sync_acceptance(
    adapter: GitHubAdapter, context: FlowContext, verdict: TerminalVerdict
) -> dict[str, Any]:
    issue_number = resolve_issue_number(context)
    if context.dry_run or not verdict.ready or issue_number is None:
        return {"checked": False, "all_met": True, "boxes": []}
    issue_data = _fetch_issue_data(adapter, issue_number)
    if issue_data is None:
        return issue_not_fetched_result(issue_number, verdict.head_sha)
    raw_boxes = [box for box in collect_issue_boxes(issue_data) if not is_superseded(str(box["text"]))]
    if not raw_boxes:
        failed_record = _clear_earlier_section(adapter, issue_number, issue_data, verdict, [])
        return _with_record_failure(criteria_not_parsed_result(issue_number, verdict.head_sha), failed_record)
    changed_paths = read_head_changed_paths(adapter.gh, verdict.pr_number, adapter.repo_dir)
    if isinstance(changed_paths, str):
        return changed_paths_not_read_result(issue_number, verdict.head_sha, changed_paths)
    is_merged = partial(pull_request_is_merged, adapter)
    attested, unconfirmed = issue_attestations(issue_data, verdict.pr_number, is_merged)
    asked = asked_texts(context, issue_data, attested)
    recorded = recorded_verdicts(context, adapter.repo_dir, verdict.head_sha, asked)
    evidence = PullRequestEvidence(
        changed_paths=tuple(changed_paths),
        ci_green=_is_ci_green(verdict),
        intent_criteria=intent_criteria(context),
        attested_criteria=attested,
        unconfirmed_attestations=unconfirmed,
        recorded=recorded.by_criterion,
        path_exists_at_head=partial(exists_at_head, adapter.repo_dir, verdict.head_sha),
        slice_card_delivers=partial(slice_card_delivers, adapter),
        deleted_or_renamed_paths=deleted_or_renamed_at_head(adapter.repo_dir, context.target_branch, verdict.head_sha),
        is_code_name=partial(resolves_to_source_code_name, adapter.repo_dir, verdict.head_sha),
    )
    earlier_met = earlier_met_rows(_earlier_resolution_body(issue_data, verdict.pr_number), with_held=True)
    evaluated = _evaluate_all_boxes(raw_boxes, evidence, earlier_met)
    if recorded.missing_cause is not None:
        failed_record = _clear_earlier_section(adapter, issue_number, issue_data, verdict, evaluated)
        unjudged = [box["text"] for box in evaluated if box["reason"] in UNVERIFIED_REASONS]
        missing = record_missing_result(issue_number, verdict.head_sha, recorded.missing_cause, unjudged)
        return _with_record_failure(missing, failed_record)
    return _record_evaluated(adapter, issue_number, issue_data, verdict, evaluated)
