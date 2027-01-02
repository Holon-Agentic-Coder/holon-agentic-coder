from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from sandbox_executor.base_ci_gate import BaseCiSeams, check_branch_base_ci, child_repairs_base
from sandbox_executor.flow.context import FlowContext, StageResult, StageStatus
from sandbox_executor.flow.git_refs import (
    _branch_prefix_refspec,
    _fetch_refspecs_error,
    _list_child_branches,
    _origin_has_branch,
)
from sandbox_executor.flow.github import ci_head_checks
from sandbox_executor.flow.github.merge import GhRunner, _merged_result, gh_runner
from sandbox_executor.flow.github.merge_message import merged_message_error
from sandbox_executor.flow.sub_intent_records import (
    _AMENDED_PARENT_HEADING,
    _fetch_child_branches,
    _item_sub_intent,
    _list_sub_intent_records,
    _match_records_to_items,
)
from sandbox_executor.ledger.rows import build_plan_id
from sandbox_executor.plan_paths import is_child_plan_branch
from sandbox_executor.ref_names import (
    FitResult,
    RefTooLongError,
    execution_id_of,
    fit_child_intent_branch,
    from_branch_ref,
    to_branch_ref,
    truncate_derived_slug,
)

PROGRESS_KEY = "children_progress"
PENDING = "pending"
IN_PROGRESS = "in_progress"
REVIEW_DONE = "review_done"
MERGED = "merged"
FAILED = "failed"
HELD = "held"
_PARENT_AMENDMENT_KEY = "parent_amendment"
_AMENDED_PARENT_SECTIONS = (
    ("goal", "Goal"),
    ("acceptance_criteria", "Acceptance criteria"),
)


def _sub_intent_depth(intent_data: dict[str, Any]) -> int:
    try:
        return max(0, int(intent_data.get("sub_intent_depth") or 0))
    except (TypeError, ValueError):
        return 0


def _child_intent_branch(parent_branch: str, index: int, slug: str) -> FitResult:
    slug = truncate_derived_slug(re.sub(r"[^a-zA-Z0-9]+", "-", slug).strip("-").lower()) or f"sub-intent-{index}"
    # why: the name comes from the parent branch and position, never the clock, so a resume derives the same branch
    return fit_child_intent_branch(parent_branch, index, slug)


def _old_form_child(repo_dir: str, plan_branch: str, index: int, slug: str) -> tuple[str, str | None] | None:
    try:
        fitted = _child_intent_branch(plan_branch, index, slug)
    except RefTooLongError:
        return None
    branch = to_branch_ref(fitted.name)
    return (branch, fitted.originals.get("child slug")) if _origin_has_branch(repo_dir, branch) else None


def initial_progress(
    items: list[dict[str, Any]], plan_branch: str, context: FlowContext, epoch: int
) -> list[dict[str, Any]]:
    repo_dir = context.target_worktree
    _fetch_child_branches(repo_dir, plan_branch)
    children_on_origin = _list_child_branches(repo_dir, from_branch_ref(plan_branch), "P")
    recorded = _match_records_to_items(items, _list_sub_intent_records(repo_dir, children_on_origin))
    # why: a child cut in the second its parent was planned would share the parent's plan id
    taken = {execution_id_of(branch) for branch in children_on_origin} | set(plan_branch.split("/"))
    progress: list[dict[str, Any]] = []
    for index, item in enumerate(items, start=1):
        slug, original_slug = _item_sub_intent(item, index)["slug"], None
        if index in recorded:
            branch = recorded[index].branch
        elif old_form := _old_form_child(repo_dir, plan_branch, index, slug):
            branch, original_slug = old_form
        else:
            plan_id = build_plan_id(epoch, plan_branch, context.agent, context.model, taken)
            taken.add(plan_id)
            branch = to_branch_ref(f"{from_branch_ref(plan_branch)}/{plan_id}")
        progress.append(
            {
                "index": index,
                "slug": slug,
                "intent_branch": branch,
                "original_slug": original_slug,
                "execution_branch": None,
                "pr_number": None,
                "pr_url": None,
                "status": PENDING,
                "merge_commit": None,
            }
        )
    return progress


def has_recorded_decomposition(stage_result: StageResult | None, plan_branch: str | None = None) -> bool:
    payload = stage_result.payload if stage_result is not None else None
    if not (isinstance(payload, dict) and payload.get("decomposed") and payload.get(PROGRESS_KEY)):
        return False
    # why: a re-plan must never resume the children of an earlier plan
    return plan_branch is None or payload.get("plan_branch") == plan_branch


def next_child_action(entry: dict[str, Any], checkpoint_exists: bool = False) -> str:
    status = entry.get("status")
    if status == MERGED:
        return "skip"
    if status == REVIEW_DONE and entry.get("pr_number"):
        return "merge"
    recorded = ("execution_branch", "pr_number", "pr_url", "intent_branch_on_origin", "origin_lookup_failed")
    if checkpoint_exists or status not in (PENDING, HELD) or any(entry.get(key) for key in recorded):
        return "resume"
    return "dispatch"


def _execution_branches(repo_dir: str, intent_branch: str) -> list[str] | None:
    intent_prefix = intent_branch.removesuffix("/_")
    if _fetch_refspecs_error(repo_dir, [_branch_prefix_refspec(intent_prefix)]) is not None:
        return None
    # why: a new-form child is a plan itself, so the plans below it belong to its own sub-intents
    if is_child_plan_branch(intent_branch):
        plans = {intent_branch}
    else:
        plans = _list_child_branches(repo_dir, intent_prefix, "P")
    branches = [
        execution for plan in plans for execution in _list_child_branches(repo_dir, plan.removesuffix("/_"), "E")
    ]
    return sorted(branches, key=lambda b: int(m.group(1)) if (m := re.search(r"/E-(\d+)-[^/]+/_$", b)) else -1)


def _child_pr(repo_dir: str, execution_branch: str, runner: GhRunner) -> tuple[dict[str, Any] | None, bool]:
    fields = "number,state,baseRefName,url,mergeCommit"
    proc = runner(["pr", "list", "--head", execution_branch, "--state", "all", "--json", fields], repo_dir)
    if proc.returncode != 0:
        return None, False
    try:
        prs = json.loads(proc.stdout or "[]")
    except ValueError:
        return None, False
    prs = [p for p in prs if isinstance(p, dict)] if isinstance(prs, list) else []
    return (max(prs, key=lambda p: int(p.get("number") or 0)) if prs else None), True


def _apply_fact(entry: dict[str, Any], key: str, value: Any, notes: list[str]) -> None:
    if value in (None, "") or entry.get(key) == value:
        return
    if entry.get(key) not in (None, ""):
        notes.append(f"sub-intent '{entry.get('slug')}': origin has {key}={value!r}, checkpoint had {entry[key]!r}")
    entry[key] = value


def _record_merged_pr(
    repo_dir: str, entry: dict[str, Any], pr: dict[str, Any], plan: str, runner: GhRunner
) -> list[str]:
    not_promoted = f"sub-intent '{entry.get('slug')}': PR #{pr.get('number')} not promoted"
    result = _merged_result(pr, plan, already_merged=True)
    # why: a PR merged into another base is only noted, so the guarded merge refuses it later
    if not result.merged:
        return [f"{not_promoted}: {result.reason}"]
    message_error = merged_message_error(repo_dir, pr.get("number"), result.merge_commit, runner)
    if message_error:
        # why: review_done sends the child to the guarded merge, which reads the message again and halts; any other
        # why: status would run the child a second time on a PR that is already merged
        entry.update(status=REVIEW_DONE, merge_error=message_error)
        return [f"{not_promoted}: {message_error}"]
    notes: list[str] = []
    entry.pop("merge_error", None)
    _apply_fact(entry, "merge_commit", result.merge_commit, notes)
    _apply_fact(entry, "status", MERGED, notes)
    return notes


def _reconcile_entry(repo_dir: str, entry: dict[str, Any], plan: str, runner: GhRunner, notes: list[str]) -> None:
    intent_branch = str(entry.get("intent_branch") or "")
    branches = _execution_branches(repo_dir, intent_branch)
    if branches is None:
        entry["origin_lookup_failed"] = True
        return
    entry["intent_branch_on_origin"] = _origin_has_branch(repo_dir, intent_branch)
    recorded = entry.get("execution_branch")
    latest = branches[-1] if branches else None
    _apply_fact(entry, "execution_branch", recorded if recorded in branches else latest, notes)
    if not entry.get("execution_branch"):
        return
    pr, ok = _child_pr(repo_dir, str(entry["execution_branch"]), runner)
    if not ok:
        entry["origin_lookup_failed"] = True
    if not ok or pr is None:
        return
    _apply_fact(entry, "pr_number", pr.get("number"), notes)
    _apply_fact(entry, "pr_url", pr.get("url"), notes)
    if str(pr.get("state") or "").upper() == "MERGED":
        notes.extend(_record_merged_pr(repo_dir, entry, pr, plan, runner))


def reconcile_with_origin(
    repo_dir: str, progress: list[dict[str, Any]], plan: str, runner: GhRunner | None = None
) -> list[str]:
    gh = gh_runner(runner)
    notes: list[str] = []
    for entry in progress:
        entry.pop("origin_lookup_failed", None)
        if entry.get("status") != MERGED:
            _reconcile_entry(repo_dir, entry, plan, gh, notes)
    return notes


def _amended_parent_lines(label: str, value: Any) -> list[str]:
    if isinstance(value, list):
        return [f"{label}:", *(f"- {entry}" for entry in value)]
    return [f"{label}: {value}"]


def _amended_child_item(item: Mapping[str, Any], index: int, amendment: Mapping[str, Any]) -> dict[str, Any]:
    original_goal = _item_sub_intent(dict(item), index)["acceptance"]
    lines = [
        line
        for field, label in _AMENDED_PARENT_SECTIONS
        if amendment.get(field) not in (None, "", [])
        for line in _amended_parent_lines(label, amendment[field])
    ]
    if not lines:
        return {**item, "goal": original_goal}
    return {**item, "goal": "\n".join([f"{original_goal}{_AMENDED_PARENT_HEADING}", *lines])}


def sub_intent_item(
    payload: Mapping[str, Any], entry: Mapping[str, Any], inherited: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    items = payload.get("sub_intents") or []
    index = int(entry["index"])
    item = items[index - 1] if 0 < index <= len(items) and isinstance(items[index - 1], dict) else {}
    # why: a split child holds no record of its own, so its children take the one it inherited
    amendment = payload.get(_PARENT_AMENDMENT_KEY) or inherited
    # why: the recorded items stay as cut, so a later amendment replaces this section instead of stacking on it
    if isinstance(amendment, Mapping) and entry.get("status") != MERGED:
        return _amended_child_item(item or {"slug": entry.get("slug")}, index, amendment)
    return item


def check_child_plan_base_ci(
    context: FlowContext,
    payload: dict[str, Any],
    entry: dict[str, Any],
    *,
    seams: BaseCiSeams | None = None,
) -> str | None:
    plan_branch = str(payload["plan_branch"])
    repair = child_repairs_base(context.intent_data, sub_intent_item(payload, entry))
    verdict = check_branch_base_ci(context, plan_branch, repair=repair, head_checks=ci_head_checks, seams=seams)
    if verdict.proceed:
        entry.pop("base_ci", None)
        entry.pop("hold_reason", None)
        return None
    entry["base_ci"] = verdict.as_record()
    if not repair:
        entry["status"] = HELD
        entry["hold_reason"] = verdict.message()
        return f"held on base CI: {verdict.message()}"
    entry["status"] = FAILED
    entry.pop("hold_reason", None)
    return f"blocked on unreadable base CI: {verdict.message()}"


def mark_held_if_base_ci_blocked(entry: dict[str, Any], results: Mapping[str, StageResult]) -> None:
    for res in results.values():
        if res.status != StageStatus.FAILED:
            continue
        base_ci = res.payload.get("base_ci") if isinstance(res.payload, Mapping) else None
        if isinstance(base_ci, dict) and base_ci.get("repairs_base") is not True:
            entry["status"] = HELD
            entry["base_ci"] = dict(base_ci)
            entry["hold_reason"] = str(res.error or "")
            return
