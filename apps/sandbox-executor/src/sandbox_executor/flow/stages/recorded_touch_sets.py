from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs_ledger import _parse_ledger_revision
from sandbox_executor.flow.host_remote import HostRemoteError, _origin_branch_tip, _retried_published_tips
from sandbox_executor.flow.trusted_widenings import (
    _read_origin_widened_paths,
    _read_origin_withdrawn_paths,
    _read_plan_record,
    _record_accepted,
    _record_amended_intent,
    _record_origin_widening,
    _record_widening,
    _restore_plan_widenings,
    _snapshot_plan_widenings,
    _TrustedStateLocationError,
    _withdraw_widening,
)
from sandbox_executor.git import run_git
from sandbox_executor.git_ref_helpers import _execution_parent_plan_branch, _resolve_branch_ref
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.out_of_touch_set_evidence import CORRECTION_RECORDED_BY
from sandbox_executor.plan_ledger_agent_edit import _Published
from sandbox_executor.plan_paths import bare_branch, is_row_of_plan, split_plan_branch
from sandbox_executor.ref_names import execution_id_of
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

_RECORDED = "recorded"
_NO_STATE = "no_state"
_ORIGIN_UNREACHABLE = "origin_unreachable"
_UNKNOWN_RUN = "unknown-run"
_AMENDMENT_WIDENING_ORIGIN = "amendment"
_STATE_WRITE_FAILURES = (OSError, ValueError, _TrustedStateLocationError)


@dataclass(frozen=True)
class _RecordedTouchSet:
    plan_id: str
    accepted: TouchSet | None
    widened: tuple[str, ...]
    status: str
    refused_reason: str = ""


def _is_replan_row_for_plan(row: dict[str, Any], plan_branch: str) -> bool:
    if is_row_of_plan(row, plan_branch):
        return True
    parent, plan_id = split_plan_branch(plan_branch)
    if not plan_id or bare_branch(str(row.get("intent_branch") or "")) != parent:
        return False
    target_bare = bare_branch(plan_branch)
    if bare_branch(str(row.get("plan_branch") or "")) == target_bare:
        return True
    replan_for = str(row.get("replan_for") or "").strip()
    if replan_for and (replan_for == plan_id or bare_branch(replan_for) == target_bare):
        return True
    return str(row.get("supersedes_plan_id") or "").strip() == plan_id


def _effective_plan_branch(context: FlowContext) -> str | None:
    if context.plan_branch:
        return str(context.plan_branch)
    if context.execution_branch:
        return _execution_parent_plan_branch(str(context.execution_branch))
    return None


def _highest_ranked_touch_set(
    rows: Sequence[dict[str, Any]], plan_branch: str
) -> tuple[tuple[int, int], TouchSet] | None:
    best: tuple[tuple[int, int], TouchSet] | None = None
    for index, row in enumerate(rows):
        parsed = TouchSet.from_row(row.get("touch_set")) if _is_replan_row_for_plan(row, plan_branch) else None
        rank = (_parse_ledger_revision(row), index)
        if parsed is not None and (best is None or rank > best[0]):
            best = (rank, parsed)
    return best


def _paths_only_a_withdrawn_amendment_held(
    repo_dir: str, plan_branch: str, rows: Sequence[dict[str, Any]]
) -> frozenset[str]:
    plan_id = _plan_key(plan_branch)
    withdrawn = _read_origin_withdrawn_paths(repo_dir, plan_id, _AMENDMENT_WIDENING_ORIGIN)
    if not withdrawn:
        return frozenset()
    held_otherwise = _read_origin_widened_paths(repo_dir, plan_id, _AMENDMENT_WIDENING_ORIGIN, other_origins=True)
    record = _read_plan_record(repo_dir, plan_id)
    planned = TouchSet.from_row(list(record.accepted)) if record is not None and record.accepted is not None else None
    if planned is None:
        plan_rows = [row for row in rows if row.get("correction_recorded_by") != CORRECTION_RECORDED_BY]
        ranked = _highest_ranked_touch_set(plan_rows, plan_branch)
        planned = ranked[1] if ranked is not None else TouchSet()
    return frozenset(withdrawn).difference(held_otherwise, (entry.path for entry in planned.entries))


def _ranked_touch_set_at_ref(repo_dir: str, ref: str, plan_branch: str) -> tuple[tuple[int, int], TouchSet] | None:
    rows = read_merged_rows_at_ref(repo_dir, ref, "plans.jsonl")
    best = _highest_ranked_touch_set(rows, plan_branch)
    if best is None:
        return None
    # why: the next review widening builds on this set, so a file kept here would be recorded in the host record again
    dropped = _paths_only_a_withdrawn_amendment_held(repo_dir, plan_branch, rows)
    return best[0], TouchSet(tuple(entry for entry in best[1].entries if entry.path not in dropped))


def _union_of_entries(touch_sets: Sequence[TouchSet]) -> TouchSet:
    if len(touch_sets) == 1:
        return touch_sets[0]
    by_path = {entry.path: entry for touch_set in touch_sets for entry in touch_set.entries}
    return TouchSet(tuple(by_path[path] for path in sorted(by_path)))


def _branch_commit(repo_dir: str, branch: str) -> str | None:
    ref = _resolve_branch_ref(repo_dir, branch)
    if not ref:
        return None
    res = run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo_dir, check=False)
    sha = res.stdout.strip() if res.returncode == 0 and isinstance(res.stdout, str) else ""
    return sha or None


def _origin_tip_commit(repo_dir: str, branch: str) -> str | None:
    # why: a forged local or remote-tracking plan ref must not hide the plan row origin really holds.
    try:
        tip = _origin_branch_tip(repo_dir, branch)
    except HostRemoteError:
        return None
    res = run_git(["cat-file", "-e", f"{tip}^{{commit}}"], cwd=repo_dir, check=False) if tip else None
    return tip if res is not None and res.returncode == 0 else None


def _top_revision_touch_set(repo_dir: str, commit: str, plan_branch: str) -> TouchSet | None:
    ranked: list[tuple[int, TouchSet]] = []
    for row in read_merged_rows_at_ref(repo_dir, commit, "plans.jsonl"):
        parsed = TouchSet.from_row(row.get("touch_set")) if _is_replan_row_for_plan(row, plan_branch) else None
        if parsed is not None:
            ranked.append((_parse_ledger_revision(row), parsed))
    if not ranked:
        return None
    top_revision = max(revision for revision, _parsed in ranked)
    return _union_of_entries([parsed for revision, parsed in ranked if revision == top_revision])


def _plan_branch_touch_set(
    repo_dir: str, plan_branch: str, target_branch: str, published: _Published | None = None
) -> TouchSet | None:
    published = published or _Published(repo_dir, list_tips=_retried_published_tips)
    plan_commit = _branch_commit(repo_dir, plan_branch)
    if plan_commit:
        touch_set = _top_revision_touch_set(repo_dir, plan_commit, plan_branch)
        # why: an agent can write any local refs/heads or refs/remotes ref, so only a commit origin holds is trusted.
        if touch_set is None or published(plan_commit):
            return touch_set
        if not published.unreachable and (origin_tip := _origin_tip_commit(repo_dir, plan_branch)):
            return _top_revision_touch_set(repo_dir, origin_tip, plan_branch)
    # why: a plan branch forks from the target branch, so without its ref the target's merged rows stand in for it.
    target_commit = _branch_commit(repo_dir, target_branch)
    if not target_commit:
        return None
    touch_set = _top_revision_touch_set(repo_dir, target_commit, plan_branch)
    return touch_set if touch_set is None or published(target_commit) else None


def _plan_key(plan_branch: str) -> str:
    plan_id = split_plan_branch(plan_branch)[1]
    return plan_id or bare_branch(plan_branch)


def _recorded_touch_set(context: FlowContext, repo_dir: str, plan_branch: str) -> _RecordedTouchSet:
    plan_id = _plan_key(plan_branch)
    record = _read_plan_record(repo_dir, plan_id)
    if record is None:
        published = _Published(repo_dir, list_tips=_retried_published_tips)
        accepted = _plan_branch_touch_set(repo_dir, plan_branch, context.target_branch, published)
        if published.unreachable:
            reason = f"origin could not be listed to verify the plan branch of {plan_id}"
            return _RecordedTouchSet(plan_id, accepted, (), _ORIGIN_UNREACHABLE, reason)
        reason = f"no host record of a widening for {plan_id}"
        return _RecordedTouchSet(plan_id, accepted, (), _NO_STATE, reason)
    accepted = TouchSet.from_row(list(record.accepted)) if record.accepted is not None else None
    if accepted is None:
        if record.accepted is not None:
            context.log(f"Ignored the malformed host-recorded touch set of {plan_id}; using the plan branch row.")
        accepted = _plan_branch_touch_set(repo_dir, plan_branch, context.target_branch)
    return _RecordedTouchSet(plan_id, accepted, record.widened, _RECORDED)


def _effective_entries(recorded: _RecordedTouchSet) -> tuple[TouchSetEntry, ...]:
    accepted = recorded.accepted.entries if recorded.accepted is not None else ()
    listed = {entry.path for entry in accepted}
    return (*accepted, *(TouchSetEntry(path) for path in recorded.widened if path not in listed))


def _effective_touch_set(recorded: _RecordedTouchSet) -> TouchSet | None:
    if recorded.accepted is None and not recorded.widened:
        return None
    return TouchSet(_effective_entries(recorded))


def _without_amendment_only_paths(
    context: FlowContext, plan_branch: str, widened: TouchSet, kept: Sequence[str]
) -> TouchSet:
    repo_dir, plan_id = context.target_worktree, _plan_key(plan_branch)
    held_otherwise = _read_origin_widened_paths(repo_dir, plan_id, _AMENDMENT_WIDENING_ORIGIN, other_origins=True)
    held = set(_read_origin_widened_paths(repo_dir, plan_id, _AMENDMENT_WIDENING_ORIGIN))
    amendment_only = held.difference(held_otherwise, kept)
    if not amendment_only:
        return widened
    accepted = _recorded_touch_set(context, repo_dir, plan_branch).accepted
    listed = {entry.path for entry in accepted.entries} if accepted is not None else set()
    dropped = amendment_only.difference(listed)
    return TouchSet(tuple(entry for entry in widened.entries if entry.path not in dropped))


def _run_identity(context: FlowContext) -> str:
    # why: deferred so importing the flow stages never loads the launcher's run tracking.
    from sandbox_executor.launcher.run_tracking import active_run

    run = active_run()
    if run is not None and run.run_id:
        return run.run_id
    execution = execution_id_of(str(context.execution_branch or ""))
    return execution or _UNKNOWN_RUN


def _record_accepted_touch_set(context: FlowContext, plan_branch: str, touch_set: TouchSet | None) -> str | None:
    if touch_set is None or context.dry_run:
        return None
    try:
        _record_accepted(context.target_worktree, _plan_key(plan_branch), touch_set.to_row(), _run_identity(context))
    except _STATE_WRITE_FAILURES as exc:
        return f"could not record the accepted touch set of {_plan_key(plan_branch)}: {exc}"
    return None


def _record_host_widening(
    context: FlowContext,
    plan_branch: str,
    paths: Sequence[str],
    reason: str,
    *,
    origin: str | None = None,
) -> str | None:
    if not paths:
        return None
    plan_id = _plan_key(plan_branch)
    run_id = _run_identity(context)
    try:
        if origin is None:
            _record_widening(context.target_worktree, plan_id, list(paths), reason, run_id)
        else:
            _record_origin_widening(context.target_worktree, plan_id, list(paths), reason, (run_id, origin))
    except _STATE_WRITE_FAILURES as exc:
        return f"could not record the widening of {plan_id}: {exc}"
    return None


def _withdraw_host_widening(context: FlowContext, plan_branch: str, paths: Sequence[str], origin: str) -> str | None:
    if not paths:
        return None
    plan_id = _plan_key(plan_branch)
    try:
        _withdraw_widening(context.target_worktree, plan_id, list(paths), origin)
    except _STATE_WRITE_FAILURES as exc:
        return f"could not withdraw the widening of {plan_id}: {exc}"
    return None


def _snapshot_host_widenings(context: FlowContext, plan_branch: str) -> tuple[dict[str, Any] | None, str | None]:
    plan_id = _plan_key(plan_branch)
    try:
        return _snapshot_plan_widenings(context.target_worktree, plan_id), None
    except _STATE_WRITE_FAILURES as exc:
        return None, f"could not snapshot the widening state of {plan_id}: {exc}"


def _restore_host_widenings(context: FlowContext, plan_branch: str, snapshot: dict[str, Any] | None) -> str | None:
    plan_id = _plan_key(plan_branch)
    try:
        _restore_plan_widenings(context.target_worktree, plan_id, snapshot)
    except _STATE_WRITE_FAILURES as exc:
        return f"could not restore the widening state of {plan_id}: {exc}"
    return None


def _record_host_amendment(context: FlowContext, row: Mapping[str, Any]) -> str | None:
    plan_branch = _effective_plan_branch(context)
    if not plan_branch or not context.target_worktree:
        return None
    plan_id = _plan_key(plan_branch)
    kept = ("scope", "out_of_scope", "reserved", "module_budget_change")
    fields = {key: row[key] for key in kept if key in row} | {"intent_branch": str(context.intent_branch)}
    try:
        _record_amended_intent(context.target_worktree, plan_id, fields)
    except _STATE_WRITE_FAILURES as exc:
        return f"could not record the amended scope of {plan_id}: {exc}"
    return None
