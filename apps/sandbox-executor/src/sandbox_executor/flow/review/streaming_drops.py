from __future__ import annotations

import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_wait import pending_checks_by_name
from sandbox_executor.flow.review import adjudication, carried_findings, fixed_run_failures, streaming_patches
from sandbox_executor.flow.review.ci_failure_routing import DEFECT
from sandbox_executor.flow.review.loop_state import _apply_resolver_outcome, undisposed_findings
from sandbox_executor.flow.review.records import _bounded_error_context, record_review_action
from sandbox_executor.git import run_git
from sandbox_executor.ledger import generate_action_id
from sandbox_executor.ledger.fragments import select_ledger_commit_paths
from sandbox_executor.ledger.order import utc_now_z

_NO_CODE_KEY = "streaming_no_code"
_SIMPLE_REASON_LABELS = {
    "empty": "empty",
    "branch_ahead": "branch ahead",
    "push_refused": "push refused",
    "resolver_error": "resolver error",
    "consolidation_error": "consolidation error",
}


@dataclass(frozen=True)
class _DroppedPatch:
    issue_key: str
    finding_ids: tuple[str, ...]
    reason: str
    detail: str = ""
    paths: tuple[str, ...] = ()
    check: str = ""


def _format_drop_reason(drop: _DroppedPatch) -> str:
    if drop.reason == "conflict":
        paths = ", ".join(drop.paths) or drop.detail or "unknown path"
        return f"conflict on {paths}"
    if drop.reason == "failed_verification":
        check = drop.check or "verification"
        return f"failed verification ({check}): {drop.detail}" if drop.detail else f"failed verification ({check})"
    label = _SIMPLE_REASON_LABELS.get(drop.reason, drop.reason or "empty")
    return f"{label} ({drop.detail})" if drop.detail else label


def _log_dropped_patches(context: FlowContext, iteration: int, drops: Sequence[_DroppedPatch]) -> None:
    for drop in drops:
        ids = ", ".join(drop.finding_ids) or drop.issue_key
        context.log(
            f"[Review Loop] Dropped streaming patch at iteration {iteration} for {ids} "
            f"({drop.issue_key}): {_format_drop_reason(drop)}."
        )


def _record_dropped_patches(
    context: FlowContext,
    exec_file: str,
    review_target: str,
    iteration: int,
    drops: Sequence[_DroppedPatch],
) -> None:
    if not exec_file or context.dry_run or not drops:
        return
    for drop in drops:
        formatted = _format_drop_reason(drop)
        row: dict[str, Any] = {
            "action_id": generate_action_id("ACT-DROP"),
            "execution_id": f"REV-DROP-{iteration}-{int(time.time())}",
            "action": f"Review Loop iteration {iteration} dropped streaming patch ({drop.issue_key}): {drop.reason}",
            "category": "code",
            "target": review_target,
            "outcome": "failure",
            "entry_type": "action",
            "action_origin": "pr_review",
            "review_iteration": iteration,
            "review_finding_ids": list(drop.finding_ids),
            "dropped_patch_reason": drop.reason,
            "dropped_patch_paths": list(drop.paths),
            "dropped_patch_check": drop.check,
            "labels": ["review", "resolver", "streaming", f"iteration-{iteration}", f"dropped-{drop.reason}"],
            "error_context": _bounded_error_context(formatted),
            "created_at": utc_now_z(),
        }
        record_review_action(context, exec_file, row)


def _same_code_head(context: FlowContext, recorded_sha: str, head_sha: str) -> bool:
    if not recorded_sha or not head_sha:
        return False
    if recorded_sha == head_sha:
        return True
    repo_dir = context.target_worktree
    if not repo_dir or not os.path.exists(os.path.join(repo_dir, ".git")):
        return False
    diff = run_git(["diff", "--name-only", "--no-renames", recorded_sha, head_sha], cwd=repo_dir, check=False)
    if diff.returncode != 0:
        return False
    paths = [line.strip() for line in (diff.stdout or "").splitlines() if line.strip()]
    return not paths or select_ledger_commit_paths(paths) == paths


def _use_single_resolver(context: FlowContext, head_sha: str) -> bool:
    record = context.review_state.get(_NO_CODE_KEY)
    if not isinstance(record, Mapping) or int(record.get("count", 0) or 0) < 1:
        return False
    return _same_code_head(context, str(record.get("head_sha") or ""), head_sha)


def _record_no_code_round(
    context: FlowContext,
    head_sha: str,
    iteration: int,
    reasons: Sequence[str],
) -> tuple[int, str]:
    record = context.review_state.get(_NO_CODE_KEY)
    if isinstance(record, Mapping) and _same_code_head(context, str(record.get("head_sha") or ""), head_sha):
        prev_count = int(record.get("count", 0) or 0)
        prev_reasons = [str(item) for item in record.get("reasons") or [] if str(item).strip()]
    else:
        prev_count, prev_reasons = 0, []
    count = prev_count + 1
    merged = list(dict.fromkeys([*prev_reasons, *(str(r).strip() for r in reasons if str(r).strip())]))
    context.review_state[_NO_CODE_KEY] = {
        "head_sha": head_sha,
        "count": count,
        "last_iteration": iteration,
        "reasons": merged,
    }
    summary = "; ".join(merged) or "no code committed"
    short_head = head_sha[:12] or "current head"
    return count, f"halted after {count} consecutive rounds with no code committed on {short_head}: {summary}"


def _clear_no_code_rounds(context: FlowContext) -> bool:
    if _NO_CODE_KEY not in context.review_state:
        return False
    context.review_state.pop(_NO_CODE_KEY, None)
    return True


def _claimed_no_code_reasons(
    issues: Sequence[Any],
    drops: Sequence[_DroppedPatch],
    consolidation_error: str | None,
) -> tuple[str, ...]:
    reasons = [_format_drop_reason(drop) for drop in drops]
    if consolidation_error:
        reasons.append(consolidation_error)
    for issue in issues:
        dispositions = getattr(getattr(issue, "outcome", None), "dispositions", ()) or ()
        has_applied = any(getattr(d, "disposition", None) == "applied" for d in dispositions)
        if has_applied and not str(getattr(issue, "patch", "") or "").strip():
            reasons.append(f"{issue.issue_key}: applied finding committed no code")
    return tuple(dict.fromkeys(r for r in reasons if r.strip()))


def _drop_for_issue(issue: Any, reason: str, detail: str) -> _DroppedPatch:
    fids = tuple(dict.fromkeys(str(f.id) for f in getattr(issue, "findings", ()) if getattr(f, "id", "")))
    return _DroppedPatch(issue.issue_key, fids, reason, detail)


def _empty_drops_for(ok: Sequence[Any]) -> tuple[_DroppedPatch, ...]:
    drops: list[_DroppedPatch] = []
    for issue in ok:
        reason = str(getattr(issue, "empty_reason", "") or "").strip()
        if not reason:
            continue
        drops.append(_drop_for_issue(issue, "empty", reason))
    return tuple(drops)


def _error_drops_for(issues: Sequence[Any]) -> tuple[_DroppedPatch, ...]:
    drops: list[_DroppedPatch] = []
    for issue in issues:
        err = str(getattr(getattr(issue, "outcome", None), "error", "") or "").strip()
        if err:
            drops.append(_drop_for_issue(issue, "resolver_error", err))
    return tuple(drops)


def _reconcile_unlanded_patches(
    input_keys: Sequence[str],
    landed_keys: Sequence[str],
    existing_drops: Sequence[_DroppedPatch],
    finding_ids_by_key: Mapping[str, tuple[str, ...]],
    fallback: tuple[str, str],
) -> list[_DroppedPatch]:
    fallback_reason, fallback_detail = fallback
    skip = set(landed_keys) | {drop.issue_key for drop in existing_drops}
    reconciled = list(existing_drops)
    for key in input_keys:
        if key not in skip:
            reconciled.append(_DroppedPatch(key, finding_ids_by_key.get(key, ()), fallback_reason, fallback_detail))
            skip.add(key)
    return reconciled


def _push_refused_drops_for(
    ok: Sequence[Any], applied: Sequence[str], push_error: str | None
) -> tuple[_DroppedPatch, ...]:
    applied_set = set(applied)
    detail = str(push_error or "push refused").strip()
    return tuple(_drop_for_issue(issue, "push_refused", detail) for issue in ok if issue.issue_key in applied_set)


def _update_no_code_streak(
    context: FlowContext,
    state: Any,
    current_sha: str,
    pushed_head: str | None,
    reasons: Sequence[str],
) -> bool:
    if pushed_head:
        _clear_no_code_rounds(context)
        return True
    if not reasons:
        return True
    count, halt_msg = _record_no_code_round(context, current_sha, state.iteration, reasons)
    if count >= 2:
        state.resolver_error = _bounded_error_context(halt_msg)
        context.log(f"[Review Loop] Halting review loop at iteration {state.iteration}: {state.resolver_error}")
        return False
    context.log(
        f"[Review Loop] Streaming round at iteration {state.iteration} committed no code ({'; '.join(reasons)}); "
        "next round will run one resolver on the branch."
    )
    return True


def _drop_streamed_ci_flake_observations(context: FlowContext, state: Any, head_sha: str) -> None:
    rejected = (*state.all_dispositions, *state.rejected_history.values())
    flaked = [
        row
        for row in state.carried_rows
        if carried_findings._carried_ci_flake_cleared_on_newer_head((row,), state.last_ci_status, rejected)
    ]
    if not flaked:
        return
    flaked_ids = {row.id for row in flaked}
    # why: the streaming-continue path never rewrites iter_findings, so a leftover row would resurrect the flaked
    # why: finding in the next iteration's blocker merge and force CHANGES_REQUESTED after the clear
    state.carried_rows = [row for row in state.carried_rows if row.id not in flaked_ids]
    state.iter_findings = [row for row in state.iter_findings if row.id not in flaked_ids]
    state.pending_dispositions = tuple(d for d in state.pending_dispositions if d.id not in flaked_ids)
    checks = ", ".join(
        dict.fromkeys(name for row in flaked for name in carried_findings._CI_CHECK_IN_SUMMARY.findall(row.summary))
    )
    context.log(
        f"[Review Loop] Cleared carried CI flake findings {', '.join(sorted(flaked_ids))} as a non-blocking "
        f"flaky observation: checks {checks} passed on {head_sha[:8] or 'current head'} and the resolver could "
        "not reproduce the failure."
    )


def _record_streaming_fixed_run(
    context: FlowContext,
    base: str,
    settled: Mapping[str, Any],
    entries: Sequence[dict[str, Any]],
    resolved: tuple[str, ...],
) -> tuple[str, ...]:
    if settled.get("source") != fixed_run_failures.GITHUB_CLI_SOURCE or not base:
        return ()
    record = {
        "checks": list(entries),
        "handed": list(resolved),
        "pending": list(pending_checks_by_name(dict(settled))),
        "recorded_at": datetime.now(UTC).strftime(fixed_run_failures.RECORDED_AT_FORMAT),
    }
    fixed_run_failures._record_fixed_run(context, base, record)
    defects = (entry for entry in entries if entry.get("classification") == DEFECT and entry.get("name"))
    return tuple(str(entry["name"]) for entry in defects if entry["name"] not in resolved)


def _apply_streaming_pass_outcome(
    rt: Any,
    state: Any,
    to_resolve: Sequence[Any],
    coord: Any,
    outcome: Any,
) -> bool:
    current_sha = state.resolved_target.head_sha or ""
    transition = _apply_resolver_outcome(state, outcome, to_resolve, current_sha)
    if transition.rejected_now:
        adjudication.record_nit_rejections(state.rejected_history, transition.rejected_now)
        rt.test_gate.accept_resolver_evidence(current_sha, transition.rejected_now)
    state.suppressed_ledger_records += rt.recorder.record(
        state.iteration, (*transition.rejected_now, *transition.to_record)
    )
    base_carried = undisposed_findings(to_resolve, state.all_dispositions) if to_resolve else []
    dropped_carried = undisposed_findings(coord.dropped_findings, state.all_dispositions)
    state.carried_rows = streaming_patches._merge_dropped_carried(base_carried, dropped_carried)
    _drop_streamed_ci_flake_observations(rt.context, state, current_sha)
    reasons = _claimed_no_code_reasons(coord._issues, coord.dropped_patches, outcome.error)
    return _update_no_code_streak(rt.context, state, current_sha, transition.pushed_head, reasons)


def _record_single_resolver_mixed_drop(rt: Any, state: Any, resolver_outcome: Any) -> str | None:
    dispositions = getattr(resolver_outcome, "dispositions", ()) or ()
    reason = streaming_patches._partial_isolation_reason(dispositions)
    if not reason:
        return None
    affected_ids = tuple(
        dict.fromkeys(
            str(d.id)
            for d in dispositions
            if getattr(d, "id", "")
            and streaming_patches._PARTIAL_ISOLATION_MARKER in str(getattr(d, "evidence", "") or "")
        )
    )
    drop = _DroppedPatch("single-resolver", affected_ids, "empty", reason)
    _log_dropped_patches(rt.context, state.iteration, (drop,))
    _record_dropped_patches(rt.context, rt.exec_file, rt.review_target, state.iteration, (drop,))
    affected_set = set(affected_ids)
    state.carried_rows = [
        streaming_patches._annotate_dropped_findings((row,), reason)[0] if row.id in affected_set else row
        for row in state.carried_rows
    ]
    return reason


def _halt_on_single_resolver_no_code(
    context: FlowContext,
    state: Any,
    current_sha: str,
    resolver_outcome: Any,
    extra_reason: str | None = None,
) -> bool:
    if not _use_single_resolver(context, current_sha):
        return False
    has_applied = any(getattr(d, "disposition", None) == "applied" for d in resolver_outcome.dispositions)
    if not (has_applied or state.carried_rows or extra_reason):
        return False
    reasons = (extra_reason,) if extra_reason else ("single resolver on branch committed no code",)
    count, halt_msg = _record_no_code_round(context, current_sha, state.iteration, reasons)
    if count < 2:
        return False
    state.resolver_error = _bounded_error_context(halt_msg)
    state.pending_dispositions = ()
    context.log(f"[Review Loop] Halting review loop at iteration {state.iteration}: {state.resolver_error}")
    return True
