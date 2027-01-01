from __future__ import annotations

import sys
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_acceptance_failure import (
    changed_paths_not_read_result,
    criteria_not_parsed_result,
    issue_not_fetched_result,
    record_missing_result,
)
from sandbox_executor.cli.commands._flow_terminal_acceptance_sync import (
    STALE_TICK_ERROR,
    SyncTarget,
    clear_earlier_section,
    record_evaluated,
    remove_earlier_section,
    with_stale_tick_failure,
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
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.criterion_evidence import read_earlier_reports, tracked_paths_at_head
from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.issue_criteria import (
    collect_issue_boxes,
    intent_criteria,
    is_superseded,
    issue_attestations,
    pull_request_is_merged,
    resolve_issue_number,
)
from sandbox_executor.flow.pr_changed_files import read_head_changed_paths
from sandbox_executor.flow.review.acceptance_check import review_consensus
from sandbox_executor.flow.review.named_path_rule import _ignored_at_head
from sandbox_executor.redaction import redact_agent_secrets


@dataclass(frozen=True)
class _EvaluatedIssue:
    target: SyncTarget
    boxes: list[dict[str, Any]]
    record_missing_cause: str | None


def fetch_issue_data(adapter: GitHubAdapter, issue_number: int) -> dict[str, Any] | None:
    proc = adapter.gh(["issue", "view", str(issue_number), "--json", "body,comments"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    return data if isinstance(data, dict) else None


def _is_ci_green(verdict: TerminalVerdict) -> bool:
    if isinstance(ci_green := getattr(verdict, "ci_green", None), bool):
        return ci_green
    ci = verdict.ci
    return isinstance(ci, dict) and ci.get("failed") == 0 and ci.get("pending") == 0 and int(ci.get("total") or 0) > 0


def _evaluate_issue(
    adapter: GitHubAdapter, context: FlowContext, verdict: TerminalVerdict, issue_number: int
) -> _EvaluatedIssue | dict[str, Any]:
    issue_data = fetch_issue_data(adapter, issue_number)
    if issue_data is None:
        return {
            **issue_not_fetched_result(issue_number, verdict.head_sha),
            STALE_TICK_ERROR: f"failed to fetch linked issue #{issue_number}",
        }
    listed_intent = intent_criteria(context)
    # why: a ticked box no earlier resolution comment reported met was ticked by a person and keeps its tick
    earlier = read_earlier_reports(issue_data, verdict.pr_number, listed_intent)
    target = SyncTarget(adapter, issue_number, issue_data, verdict, earlier)
    raw_boxes = [box for box in collect_issue_boxes(issue_data) if not is_superseded(str(box["text"]))]
    if not raw_boxes:
        failure = clear_earlier_section(target, [])
        return with_stale_tick_failure(criteria_not_parsed_result(issue_number, verdict.head_sha), failure)
    changed_paths = read_head_changed_paths(adapter.gh, verdict.pr_number, adapter.repo_dir)
    if isinstance(changed_paths, str):
        removal_failure = remove_earlier_section(adapter, issue_number, str(issue_data.get("body") or ""))
        return with_stale_tick_failure(
            changed_paths_not_read_result(issue_number, verdict.head_sha, changed_paths), removal_failure
        )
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
        ignored_at_head=partial(_ignored_at_head, adapter.repo_dir, verdict.head_sha),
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
        failure = clear_earlier_section(issue.target, issue.boxes)
        unjudged = [box["text"] for box in issue.boxes if box["reason"] in UNVERIFIED_REASONS]
        result = record_missing_result(issue_number, verdict.head_sha, issue.record_missing_cause, unjudged)
        return with_stale_tick_failure(result, failure)
    return record_evaluated(issue.target, issue.boxes)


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
        if issue["error"] == ACCEPTANCE_CRITERIA_NOT_PARSED:
            return issue.get(STALE_TICK_ERROR)
        cause = str(issue.get("cause") or issue["error"])
        extra = issue.get(STALE_TICK_ERROR)
        return f"{cause}; {extra}" if extra and extra != cause else cause
    return clear_earlier_section(issue.target, issue.boxes)


def reported_stale_tick_error(failure: str | None) -> dict[str, str]:
    if failure is None:
        return {}
    cause = redact_agent_secrets(failure)
    print(f"WARNING: stale acceptance ticks were not removed: {cause}", file=sys.stderr)
    return {STALE_TICK_ERROR: cause}
