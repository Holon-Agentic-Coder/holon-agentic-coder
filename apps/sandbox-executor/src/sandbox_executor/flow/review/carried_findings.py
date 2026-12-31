from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, NamedTuple

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_policy import _is_passed, _is_pending
from sandbox_executor.flow.review import delta_review
from sandbox_executor.flow.review.blocked_on_record import _BLOCKED_ON_KEY, _active_blocked_on, _set_blocked_on
from sandbox_executor.flow.review.carried_settlement import await_green_ci, forget_awaiting_green_ci, settle_on_green_ci
from sandbox_executor.flow.review.carried_settlement import ci_status_is_green as _ci_status_is_green
from sandbox_executor.flow.review.handed_on_patch import _forget_handed_on_patch, _take_back_handed_on_patch
from sandbox_executor.flow.review.resolver import (
    DispositionRecorder,
    ResolverInput,
    ResolverOutcome,
    _invoke_resolver_pass,
)
from sandbox_executor.flow.review.resolver_partial_edits import _preserve_partial_resolver_edits
from sandbox_executor.resolver_evidence import REJECTED
from sandbox_executor.review_finding_outcomes import with_own_ids
from sandbox_executor.review_report import (
    FindingDisposition,
    FindingRow,
    finding_signature,
    serialize_finding_for_resolver,
)
from sandbox_executor.review_target import ReviewTarget

logger = logging.getLogger(__name__)

_DECIDED = frozenset({"applied", REJECTED})
_CLEAN_TREE_REASON = "pre-iteration carried-finding resolver produced no code diff (nothing to commit)"
_CARRIED_CI_RUN_ID = re.compile(r"FIND-CI-.+-RUN\Z")
_FLAKY_NOTE = "as a non-blocking flaky observation (the resolver could not reproduce)"
# why: check names carry spaces and parentheses, so extraction anchors on the summary's own check listing
_CI_CHECK_IN_SUMMARY = re.compile(r"(?:failed these checks: |\)\s*;\s*)(.+?) \(run ")


def serialize_open(findings: Iterable[FindingRow], action_ids: Mapping[str, str]) -> list[dict[str, Any]]:
    def intro(row: FindingRow) -> str | None:
        signature = str(finding_signature(row.severity, row.path, row.line, row.summary))
        return action_ids.get(row.id) or action_ids.get(signature)

    return [serialize_finding_for_resolver(row, introduced_by_action_id=intro(row)) for row in findings]


def _row_from(entry: Any) -> FindingRow | None:
    if not isinstance(entry, Mapping) or not str(entry.get("id") or "").strip() or not entry.get("summary"):
        return None
    line = entry.get("line")
    reviewers = entry.get("reviewers") or ()
    return FindingRow(
        id=str(entry["id"]).strip(),
        severity=str(entry.get("severity") or "nit"),
        path=str(entry.get("path") or ""),
        line=line if isinstance(line, int) and not isinstance(line, bool) and line >= 1 else None,
        reviewers=tuple(i for i in reviewers if isinstance(i, int)) if isinstance(reviewers, list) else (),
        summary=str(entry["summary"]),
        recommendation=str(entry.get("recommendation") or ""),
    )


def deserialize_carried(raw: Any) -> tuple[list[FindingRow], dict[str, str]]:
    rows: list[FindingRow] = []
    action_ids: dict[str, str] = {}
    for entry in raw if isinstance(raw, list) else []:
        row = _row_from(entry)
        if row is None:
            logger.warning("Skipping a malformed carried review finding: %r", entry)
            continue
        rows.append(row)
        if intro := str(entry.get("introduced_by_action_id") or "").strip():
            action_ids[row.id] = intro
            action_ids.setdefault(str(finding_signature(row.severity, row.path, row.line, row.summary)), intro)
    return with_own_ids(rows), action_ids


def merge_findings(fresh: Sequence[FindingRow], carried: Sequence[FindingRow]) -> list[FindingRow]:
    merged: dict[tuple[str, str, int | None, str], FindingRow] = {}
    for row in (*carried, *fresh):
        merged.setdefault(finding_signature(row.severity, row.path, row.line, row.summary), row)
    return with_own_ids(merged.values())


def undisposed(carried: Sequence[FindingRow], dispositions: Iterable[FindingDisposition]) -> list[FindingRow]:
    decided = {
        finding_signature(d.severity, d.path, d.line, d.summary) for d in dispositions if d.disposition in _DECIDED
    }
    return [row for row in carried if finding_signature(row.severity, row.path, row.line, row.summary) not in decided]


def carried_blocker(carried: Sequence[FindingRow]) -> str:
    names = ", ".join(f"{row.id} ({row.path}{'' if row.line is None else f':{row.line}'})" for row in carried)
    return f"{len(carried)} finding(s) from an earlier iteration have no disposition: {names}" if carried else ""


@dataclass(frozen=True)
class CarriedPass:
    context: FlowContext
    target: ReviewTarget
    iteration: int
    run_resolver_fn: Callable[..., Any] | None
    recorder: DispositionRecorder
    advance_after_failure: Callable[[ResolverOutcome], tuple[ReviewTarget | None, str]] | None = None


@dataclass(frozen=True)
class _CarriedPrePassDeps:
    probe_ci: Callable[[], Mapping[str, Any]] | None = None
    sync_target: Callable[[ReviewTarget], tuple[ReviewTarget | None, str | None]] | None = None
    record_rejected: Callable[[int, ResolverOutcome], None] | None = None


@dataclass(frozen=True)
class _CarriedPrePassResult:
    outcome: ResolverOutcome | None
    carried_rows: list[FindingRow]
    pending_dispositions: tuple[FindingDisposition, ...]
    head_sha: str
    head_changed: bool
    resolver_error: str | None
    blocked_on: dict[str, Any] | None


class _ClearNote(NamedTuple):
    phase: str
    head: str = ""
    flake: bool = False


def _format_ci_finding_label(finding_ids: Sequence[str]) -> str:
    return f"{'finding' if len(finding_ids) == 1 else 'findings'} {', '.join(finding_ids)}"


def _probe_ci_for_ci_rows(rows: Sequence[FindingRow], probe_ci: Callable[[], Any] | None) -> Any:
    if probe_ci is None or not rows or not all(row.id.startswith("FIND-CI-") for row in rows):
        return None
    return probe_ci()


def _passing_ci_check_names(ci_status: Any) -> set[str]:
    entries = [entry for entry in ci_status.get("checks") or () if isinstance(entry, Mapping)]
    return {str(entry.get("name") or "") for entry in entries if not _is_pending(entry) and _is_passed(entry)}


def _carried_ci_flake_cleared_on_newer_head(
    rows: Sequence[FindingRow], ci_status: Any, rejected: Sequence[FindingDisposition]
) -> bool:
    names = [name.strip() for row in rows for name in _CI_CHECK_IN_SUMMARY.findall(row.summary)]
    if not all(_CARRIED_CI_RUN_ID.match(row.id) for row in rows) or not names:
        return False
    if not _passing_ci_check_names(ci_status).issuperset(names):
        return False
    by_signature = {finding_signature(d.severity, d.path, d.line, d.summary): d for d in rejected}
    return all(
        (disposition := by_signature.get(finding_signature(row.severity, row.path, row.line, row.summary))) is not None
        and disposition.disposition == REJECTED
        and "could not reproduce" in (disposition.evidence or "").lower()
        for row in rows
    )


def _clear_stale_ci_finding(
    run: CarriedPass, carried: Sequence[FindingRow], deps: _CarriedPrePassDeps
) -> tuple[bool, str, bool, bool]:
    head_sha = run.target.head_sha
    status = _probe_ci_for_ci_rows(carried, deps.probe_ci)
    if deps.probe_ci is None or status is None:
        return False, head_sha, False, False
    flake = _carried_ci_flake_cleared_on_newer_head(carried, status, run.recorder.all_dispositions)
    if _ci_status_is_green(status) or flake:
        return True, head_sha, False, flake
    if deps.sync_target is None:
        return False, head_sha, False, False
    synced, sync_err = deps.sync_target(run.target)
    if sync_err is not None or synced is None or not synced.head_sha or synced.head_sha == head_sha:
        return False, head_sha, False, False
    return _ci_status_is_green(deps.probe_ci()), synced.head_sha, True, False


def _handle_clean_tree_outcome(
    carried: Sequence[FindingRow], run: CarriedPass, outcome: ResolverOutcome, deps: _CarriedPrePassDeps
) -> _CarriedPrePassResult:
    cleared, updated_head_sha, head_changed, flake = _clear_stale_ci_finding(run, carried, deps)
    if cleared:
        return _clear_stale_ci_result(
            run, carried, _ClearNote("after clean-tree resolver pass", updated_head_sha, flake), outcome
        )
    _take_back_handed_on_patch(run.context)
    record = _set_blocked_on(run.context, updated_head_sha, carried, _CLEAN_TREE_REASON)
    ids = ", ".join(record["finding_ids"])
    run.context.log(f"[Review Loop] Halting once on blocked_on ({ids}): {_CLEAN_TREE_REASON}.")
    return _CarriedPrePassResult(outcome, list(carried), (), updated_head_sha, head_changed, None, record)


def resolve_carried_first(
    carried: Sequence[FindingRow], action_ids: Mapping[str, str], run: CarriedPass
) -> tuple[ResolverOutcome, list[FindingRow], tuple[FindingDisposition, ...]]:
    run.context.log(
        f"[Review Loop] Resolving {len(carried)} carried finding(s) from an earlier iteration before reviewing."
    )
    resolver_input = ResolverInput(findings=list(carried), action_ids=dict(action_ids))
    outcome = _invoke_resolver_pass(run.context, run.target, run.iteration, resolver_input, run.run_resolver_fn)
    if outcome.error and not run.context.dry_run:
        outcome = _preserve_partial_resolver_edits(run.context, run.iteration, outcome)
    if outcome.error:
        return outcome, list(carried), ()
    decided = [d for d in outcome.dispositions if d.disposition in (_DECIDED if outcome.pushed else {REJECTED})]
    # why: the loop records an unpushed fix later, as it does for its own, so it does not block approval
    pending = () if outcome.pushed else tuple(d for d in outcome.dispositions if d.disposition == "applied")
    run.recorder.record(run.iteration, decided)
    return outcome, undisposed(carried, run.recorder.all_dispositions), pending


def _resolved_head(outcome: ResolverOutcome | None, fallback_sha: str) -> tuple[str, bool]:
    if outcome is not None and outcome.pushed and outcome.head_sha:
        return outcome.head_sha, True
    return fallback_sha, False


def _clear_stale_ci_result(
    run: CarriedPass,
    carried: Sequence[FindingRow],
    note: _ClearNote,
    outcome: ResolverOutcome | None = None,
) -> _CarriedPrePassResult:
    run.context.review_state.pop(_BLOCKED_ON_KEY, None)
    if note.head:
        updated_sha, head_changed = note.head, note.head != run.target.head_sha
    else:
        updated_sha, head_changed = _resolved_head(outcome, run.target.head_sha)
    # why: a flake clear can happen while overall CI is red, so the log must not claim the CI is green
    head_note = updated_sha[:8] or "current head"
    reason = f"on head {head_note} {_FLAKY_NOTE}" if note.flake else f"(CI is green on {head_note})"
    run.context.log(
        f"[Review Loop] Cleared stale CI carried {_format_ci_finding_label([row.id for row in carried])} "
        f"{note.phase} {reason}."
    )
    return _CarriedPrePassResult(outcome, [], (), updated_sha, head_changed, None, None)


def _stamp_clean_tree_applied(
    run: CarriedPass,
    outcome: ResolverOutcome,
    pending: tuple[FindingDisposition, ...],
    deps: _CarriedPrePassDeps,
) -> tuple[FindingDisposition, ...]:
    head_sha = run.target.head_sha
    if outcome.pushed or not pending or not head_sha or deps.probe_ci is None:
        return pending
    last_reviewed = str(delta_review.delta_state_of(run.context).get("last_reviewed_head") or "")
    # why: a finding raised on this same head without a new push is an unpushed fix, not an earlier-commit fix
    if last_reviewed == head_sha:
        return pending
    if not _ci_status_is_green(deps.probe_ci()):
        await_green_ci(run.context, pending)
        return pending
    stamped = tuple(
        replace(d, commit_sha=d.commit_sha or head_sha) if d.disposition == "applied" else d for d in pending
    )
    run.context.log(
        f"[Review Loop] Marked {len(stamped)} clean-tree carried finding(s) disposed on {head_sha[:8]} (CI is green)."
    )
    return stamped


def _finish_clean_carried_pass(
    run: CarriedPass,
    outcome: ResolverOutcome,
    remaining: list[FindingRow],
    pending: tuple[FindingDisposition, ...],
    deps: _CarriedPrePassDeps,
) -> _CarriedPrePassResult:
    if _ci_status_is_green(_probe_ci_for_ci_rows(remaining, deps.probe_ci)):
        result = _clear_stale_ci_result(run, remaining, _ClearNote("after resolver pass"), outcome)
        cleared = {row.id for row in remaining}
        return replace(result, pending_dispositions=tuple(d for d in pending if d.id not in cleared))
    pending = _stamp_clean_tree_applied(run, outcome, pending, deps)
    run.context.review_state.pop(_BLOCKED_ON_KEY, None)
    updated_sha, head_changed = _resolved_head(outcome, run.target.head_sha)
    return _CarriedPrePassResult(outcome, remaining, pending, updated_sha, head_changed, None, None)


def _run_pre_iteration_carried_pass(
    carried: Sequence[FindingRow],
    action_ids: Mapping[str, str],
    run: CarriedPass,
    deps: _CarriedPrePassDeps,
) -> _CarriedPrePassResult:
    if _ci_status_is_green(_probe_ci_for_ci_rows(carried, deps.probe_ci)):
        return _clear_stale_ci_result(run, carried, _ClearNote("before resolver pass"))
    existing = _active_blocked_on(run.context, run.target.head_sha)
    if existing is not None:
        run.context.log(
            f"[Review Loop] Already halted on blocked_on for head {run.target.head_sha[:8]}: {existing.get('reason')}."
        )
        return _CarriedPrePassResult(None, list(carried), (), run.target.head_sha, False, None, existing)
    delta_review.record_addressed_findings(run.context, carried)
    forget_awaiting_green_ci(run.context)
    outcome, remaining, pending = resolve_carried_first(carried, action_ids, run)
    if outcome.error is None:
        if outcome.pushed:
            _forget_handed_on_patch(run.context)
        return _finish_clean_carried_pass(run, outcome, remaining, pending, deps)
    if outcome.error and "nothing to commit" in outcome.error.lower():
        return _handle_clean_tree_outcome(carried, run, outcome, deps)
    if deps.record_rejected is not None:
        deps.record_rejected(run.iteration, outcome)
    advanced, error = run.advance_after_failure(outcome) if run.advance_after_failure else (None, outcome.error)
    if advanced is not None:
        result = _run_pre_iteration_carried_pass(carried, action_ids, replace(run, target=advanced), deps)
        # why: the correction row moved the head, so the round starts on it even if the second pass pushed nothing.
        return replace(result, head_changed=True)
    run.context.log(f"[Review Loop] Carried-finding resolver pass failed, no review iteration starts: {error}")
    return _CarriedPrePassResult(outcome, remaining, (), run.target.head_sha, False, error, None)


def _clear_stale_ci_in_loop(context: FlowContext, state: Any, ci_finding: bool) -> bool:
    ci_status = _probe_ci_for_ci_rows(state.carried_rows, lambda: state.last_ci_status)
    if ci_finding or ci_status is None:
        return not ci_finding and settle_on_green_ci(context, state)
    rejected = (*state.all_dispositions, *state.rejected_history.values())
    flake_cleared = _carried_ci_flake_cleared_on_newer_head(state.carried_rows, ci_status, rejected)
    if not (_ci_status_is_green(ci_status) or flake_cleared):
        return settle_on_green_ci(context, state)
    finding_ids = [row.id for row in state.carried_rows]
    cleared_ids = set(finding_ids)
    context.review_state.pop(_BLOCKED_ON_KEY, None)
    state.carried_rows = []
    state.pending_dispositions = tuple(d for d in state.pending_dispositions if d.id not in cleared_ids)
    state.iter_findings = [row for row in state.iter_findings if row.id not in cleared_ids]
    head_sha = state.reviewed_head_sha or ""
    note = f" {_FLAKY_NOTE}" if flake_cleared else ""
    context.log(
        f"[Review Loop] Cleared stale CI carried {_format_ci_finding_label(finding_ids)} in loop "
        f"on head {head_sha[:8] or 'current head'}{note}."
    )
    return True
