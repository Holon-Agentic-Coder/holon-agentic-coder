from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    AcceptanceReplyFailure,
    criteria_verdicts,
    unmet_criteria,
)
from sandbox_executor.flow.context import FlowContext, FlowStage, StageStatus
from sandbox_executor.flow.github.adapter import (
    GitHubAdapter,
    pr_set_draft_state,
)
from sandbox_executor.flow.github.ci_reverify import UNVERIFIED
from sandbox_executor.flow.github.pr_halt_classify import HaltRootCause, classify_halt_cause
from sandbox_executor.flow.github.pr_hold_clear import clear_held_pr
from sandbox_executor.flow.github.pr_lifecycle import open_pr_lifecycle
from sandbox_executor.flow.github.pr_links import superseded_by_sentence
from sandbox_executor.flow.issue_criteria import resolve_issue_number
from sandbox_executor.flow.review.acceptance_check import ACCEPTANCE_FAILURE_KEY, COVERS_HEAD_KEY
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.flow.review_restart import approval_stands
from sandbox_executor.redaction import redact_agent_secrets

_PIPELINE_STAGE_ORDER = (
    FlowStage.INTENT,
    FlowStage.PLAN,
    FlowStage.EXECUTE,
    FlowStage.REVIEW,
    FlowStage.CALIBRATE,
)
_MAX_COMMENT_CHARS = 4000
_HALTED_BEFORE_APPROVAL = "halted before approval"
_ENDED_BEFORE_FINAL_HEAD_CI = "ended before CI passed on the final head"
_MERGED_STATUS = "merged"


@dataclass(frozen=True)
class _PrHoldRequest:
    target: str
    comment_body: str
    marker: str


def on_hold_marker(cause_key: str) -> str:
    return f"<!-- holon-pr-on-hold:{cause_key} -->"


def superseded_marker(replacement_pr: int) -> str:
    return f"<!-- holon-pr-superseded-by:#{replacement_pr} -->"


def _positive_pr_number(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _comment_has_marker(comments: Any, marker: str) -> bool:
    if not isinstance(comments, list):
        return False
    return any(isinstance(item, dict) and marker in str(item.get("body") or "") for item in comments)


def _review_consensus(context: FlowContext) -> dict[str, Any]:
    review = context.stage_results.get(FlowStage.REVIEW.value)
    payload = review.payload if review is not None and isinstance(review.payload, dict) else {}
    consensus = payload.get("consensus")
    return consensus if isinstance(consensus, dict) else {}


def _unmet_in_record(record: Any, head: Any) -> list[tuple[str, str]] | None:
    if not isinstance(record, dict) or not head or head not in (record.get("head_sha"), record.get(COVERS_HEAD_KEY)):
        return None
    criteria = record.get("criteria")
    verdicts = criteria_verdicts(record.get("verdicts"), criteria if isinstance(criteria, list) else [])
    return None if isinstance(verdicts, AcceptanceReplyFailure) else unmet_criteria(verdicts)


def _acceptance_hold(context: FlowContext) -> tuple[str, str] | None:
    consensus = _review_consensus(context)
    if failure := consensus.get(ACCEPTANCE_FAILURE_KEY):
        return "acceptance-check-failed", f"Acceptance check failed: {failure}"
    if context.dry_run or consensus.get("status") == _MERGED_STATUS or resolve_issue_number(context) is None:
        return None
    head = consensus.get("target_commit")
    unmet = _unmet_in_record(consensus.get(ACCEPTANCE_RECORD_KEY), head)
    if unmet is None:
        return "acceptance-unverified", f"No acceptance record covers head {head}."
    if not unmet:
        return None
    bullets = "".join(f"\n  - {criterion}: {reason}" for criterion, reason in unmet)
    return "acceptance-unmet", f"{len(unmet)} acceptance criteria unmet:{bullets}"


def is_flow_approved(context: FlowContext) -> bool:
    if not context.stage_results:
        return False
    if any(result.status == StageStatus.FAILED for result in context.stage_results.values()):
        return False
    review = context.stage_results.get(FlowStage.REVIEW.value)
    if review is None or not approval_stands(context, review):
        return False
    calibrate = context.stage_results.get(FlowStage.CALIBRATE.value)
    calibrated = calibrate is None or calibrate.status != StageStatus.FAILED
    return calibrated and _acceptance_hold(context) is None


def _halt_cause(context: FlowContext) -> tuple[str, str]:
    for stage in _PIPELINE_STAGE_ORDER:
        result = context.stage_results.get(stage.value)
        if result is not None and result.status == StageStatus.FAILED:
            detail = redact_agent_secrets(str(result.error or f"stage '{stage.value}' failed")).strip()
            return f"{stage.value}-failed", f"Stage `{stage.value}` failed: {detail}"
    review = context.stage_results.get(FlowStage.REVIEW.value)
    if review is not None and not approval_stands(context, review):
        detail = redact_agent_secrets(str(review.error or f"review status '{review.status.value}'")).strip()
        return f"review-{review.status.value}", f"Stage `review` did not approve ({review.status.value}): {detail}"
    if (acceptance_hold := _acceptance_hold(context)) is not None:
        return acceptance_hold
    return "flow-halted", "Flow halted before approval."


def _unverified_final_head_report(context: FlowContext) -> str | None:
    calibrate = context.stage_results.get(FlowStage.CALIBRATE.value)
    if calibrate is None or not isinstance(calibrate.payload, dict):
        return None
    verdict = calibrate.payload.get("ci_verdict")
    if not isinstance(verdict, dict) or verdict.get("verdict") != UNVERIFIED:
        return None
    return str(verdict.get("report") or "CI on the final head is not verified.")


def _hold_cause(context: FlowContext) -> tuple[str, str, str] | None:
    if not is_flow_approved(context):
        return (*_halt_cause(context), _HALTED_BEFORE_APPROVAL)
    report = _unverified_final_head_report(context)
    if report is None:
        return None
    return "final-head-ci-unverified", report, _ENDED_BEFORE_FINAL_HEAD_CI


def _render_on_hold_comment(cause_key: str, description: str, reason: str = _HALTED_BEFORE_APPROVAL) -> str:
    body = (
        "**On Hold (Holon Flow Halted)**\n\n"
        f"This PR was reverted to draft because `holon flow` {reason}.\n\n"
        f"- **Cause:** {redact_agent_secrets(description)}"
    )
    if len(body) > _MAX_COMMENT_CHARS:
        body = f"{body[: _MAX_COMMENT_CHARS - 3]}..."
    return f"{body}\n\n{on_hold_marker(cause_key)}"


def _render_superseded_comment(replacement_pr: int, pr_url: str | None = None) -> str:
    body = (
        f"{superseded_by_sentence(replacement_pr, pr_url)}\n\n"
        "**On Hold (Superseded PR)**\n\n"
        f"This PR is superseded by replacement PR #{replacement_pr} and has been marked as draft."
    )
    return f"{body}\n\n{superseded_marker(replacement_pr)}"


def _resolve_pr_target(context: FlowContext) -> str | None:
    review = context.stage_results.get(FlowStage.REVIEW.value)
    if review is not None and isinstance(review.payload, dict):
        pr_info = review.payload.get("pr")
        if isinstance(pr_info, dict):
            pr_number = _positive_pr_number(pr_info.get("pr_number"))
            if pr_number is not None:
                return str(pr_number)
    branch = str(context.execution_branch or "").strip()
    return branch or None


def _apply_draft_state(
    adapter: GitHubAdapter,
    pr_ref: str,
    is_draft: bool,
    log: Callable[[str], None],
) -> tuple[bool, bool, str | None]:
    if is_draft:
        return True, False, None
    res = pr_set_draft_state(adapter, pr_ref, draft=True)
    if res.ok:
        return False, True, None
    err = redact_agent_secrets(res.error or res.output or "gh pr ready --undo failed")
    log(f"WARNING: Failed to revert PR {pr_ref} to draft: {err}")
    return False, False, err


def _apply_comment_state(
    adapter: GitHubAdapter,
    pr_ref: str,
    comments: Any,
    request: _PrHoldRequest,
    log: Callable[[str], None],
) -> tuple[bool, bool, str | None]:
    if _comment_has_marker(comments, request.marker):
        return True, False, None
    res = adapter.gh_result(["pr", "comment", pr_ref, "--body", request.comment_body])
    if res.ok:
        return False, True, None
    err = redact_agent_secrets(res.error or res.output or "gh pr comment failed")
    log(f"WARNING: Failed to post on-hold comment on PR {pr_ref}: {err}")
    return False, False, err


def _ensure_draft_and_comment(
    adapter: GitHubAdapter,
    request: _PrHoldRequest,
    log: Callable[[str], None],
) -> dict[str, Any]:
    try:
        data, early_result = open_pr_lifecycle(adapter, request.target, log, "draft/on-hold transition")
        if early_result is not None or data is None:
            return early_result or {"target": request.target, "ok": False, "skipped": False, "error": "no PR view"}
        pr_ref = str(data.get("number") or request.target)
        already_draft, marked_draft, draft_err = _apply_draft_state(adapter, pr_ref, bool(data.get("isDraft")), log)
        already_commented, commented, comment_err = _apply_comment_state(
            adapter, pr_ref, data.get("comments"), request, log
        )
        return {
            "target": pr_ref,
            "ok": draft_err is None and comment_err is None,
            "skipped": False,
            "already_draft": already_draft,
            "marked_draft": marked_draft,
            "already_commented": already_commented,
            "commented": commented,
            "draft_error": draft_err,
            "comment_error": comment_err,
        }
    except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError) as exc:
        err = redact_agent_secrets(str(exc))
        log(f"WARNING: Unexpected error updating PR {request.target} on hold: {err}")
        return {"target": request.target, "ok": False, "skipped": False, "error": err}


def _dedup_superseded_targets(raw_targets: list[int], replacement_pr: int) -> list[int]:
    seen: set[int] = set()
    targets: list[int] = []
    for item in raw_targets:
        number = _positive_pr_number(item)
        if number is None or number == replacement_pr or number in seen:
            continue
        seen.add(number)
        targets.append(number)
    return targets


def _guarded_context_skip(context: FlowContext) -> dict[str, Any] | None:
    if getattr(context, "dry_run", False):
        return {"ok": True, "skipped": True, "reason": "dry_run"}
    if getattr(context, "skip_push", False):
        return {"ok": True, "skipped": True, "reason": "skip_push"}
    return None


def _resourcing_auto_continue(target: str, cause_key: str) -> dict[str, Any]:
    return {
        "target": target,
        "ok": True,
        "skipped": True,
        "reason": "resourcing_auto_continue",
        "root_cause": HaltRootCause.RESOURCING.value,
        "auto_continuable": True,
        "cause_key": cause_key,
    }


def hold_halted_pr(context: FlowContext, *, github: GitHubAdapter | None = None) -> dict[str, Any]:
    guarded_skip = _guarded_context_skip(context)
    if guarded_skip is not None:
        return guarded_skip
    target = _resolve_pr_target(context)
    if not target:
        return {"ok": True, "skipped": True, "reason": "no_pr_target"}
    try:
        adapter = github or GitHubAdapter(context.target_worktree, review_proxy_env(context))
        hold_cause = _hold_cause(context)
        if hold_cause is None:
            return clear_held_pr(adapter, target, context.log)
        cause_key, description, reason = hold_cause
        classification = classify_halt_cause(context, cause_key, description)
        if classification.root_cause is HaltRootCause.RESOURCING:
            context.log(
                f"PR {target} hold skipped: auto-continuable resourcing halt ({classification.reason}); "
                "leaving the PR untouched so the flow can continue."
            )
            return _resourcing_auto_continue(target, cause_key)
        request = _PrHoldRequest(
            target=target,
            comment_body=_render_on_hold_comment(cause_key, description, reason),
            marker=on_hold_marker(cause_key),
        )
        hold_result = _ensure_draft_and_comment(adapter, request, context.log)
        if hold_result.get("ok") and hold_result.get("skipped") is False:
            hold_result["root_cause"] = classification.root_cause.value
        return hold_result
    except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError) as exc:
        err = redact_agent_secrets(str(exc))
        context.log(f"WARNING: Failed to put halted PR {target} on hold: {err}")
        return {"target": target, "ok": False, "skipped": False, "error": err}


def _replacement_pr_url(pr_res: dict[str, Any]) -> str | None:
    pr_url = pr_res.get("pr_url")
    return pr_url if isinstance(pr_url, str) and pr_url.strip() else None


def hold_superseded_prs(
    context: FlowContext,
    pr_res: Any,
    *,
    github: GitHubAdapter | None = None,
) -> list[dict[str, Any]]:
    superseded = getattr(context, "superseded_pull_requests", None)
    if getattr(context, "dry_run", False) or getattr(context, "skip_push", False) or not superseded:
        return []
    if not isinstance(pr_res, dict) or not pr_res.get("success"):
        return []
    replacement_pr = _positive_pr_number(pr_res.get("pr_number"))
    if replacement_pr is None:
        return []
    targets = _dedup_superseded_targets(superseded, replacement_pr)
    if not targets:
        return []
    try:
        adapter = github or GitHubAdapter(context.target_worktree, review_proxy_env(context))
        comment_body = _render_superseded_comment(replacement_pr, _replacement_pr_url(pr_res))
        marker = superseded_marker(replacement_pr)
        return [
            _ensure_draft_and_comment(adapter, _PrHoldRequest(str(pr_num), comment_body, marker), context.log)
            for pr_num in targets
        ]
    except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError) as exc:
        err = redact_agent_secrets(str(exc))
        context.log(f"WARNING: Failed to put superseded PRs on hold: {err}")
        return [{"ok": False, "skipped": False, "error": err}]
