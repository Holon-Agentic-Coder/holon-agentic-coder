from __future__ import annotations

import enum
import itertools
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import LOCAL_HEAD_REF_PREFIX, ORIGIN_REF_PREFIX, _resolve_branch_ref
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.ledger import LedgerRewriteError, read_merged_rows_at_ref
from sandbox_executor.naming import parse_stage_id
from sandbox_executor.plan_paths import is_child_plan_branch, is_row_of_plan, split_plan_branch
from sandbox_executor.ref_names import from_branch_ref

_NOTHING_WRITTEN = "Nothing was written: no ledger row, no branch and no pull request."
_GOAL_FIELDS = ("goal", "acceptance_criteria")
_PROBE_ERRORS = (OSError, TimeoutError, GitCommandError)
_LEDGER_READ_ERRORS = (LedgerRewriteError, OSError, RuntimeError, TimeoutError, ValueError)
_REF_PRESENT, _REF_ABSENT = 0, 1


class _PlanBranchPresence(enum.Enum):
    ON_ORIGIN = "on origin"
    LOCAL_ONLY = "local only"
    MISSING = "missing"


class _PlanBranchProbeError(RuntimeError):
    def __init__(self, probe: str, cause: str) -> None:
        self.probe = probe
        super().__init__(f"the git probe `{probe}` failed ({cause})")


def _ref_exists(repo_dir: str, ref: str) -> bool:
    argv = ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"]
    probe = f"git {' '.join(argv)}"
    try:
        result = run_git(argv, cwd=repo_dir, check=False)
    except _PROBE_ERRORS as exc:
        raise _PlanBranchProbeError(probe, str(exc).strip() or type(exc).__name__) from exc
    if result.returncode not in (_REF_PRESENT, _REF_ABSENT):
        raise _PlanBranchProbeError(probe, f"exit code {result.returncode}")
    return result.returncode == _REF_PRESENT


def _probe_plan_branch(repo_dir: str, branch: str) -> _PlanBranchPresence:
    if _ref_exists(repo_dir, f"{ORIGIN_REF_PREFIX}{branch}"):
        return _PlanBranchPresence.ON_ORIGIN
    if _ref_exists(repo_dir, f"{LOCAL_HEAD_REF_PREFIX}{branch}"):
        return _PlanBranchPresence.LOCAL_ONLY
    return _PlanBranchPresence.MISSING


def _is_sub_intent_flow(context: Any) -> bool:
    intent_prefix = from_branch_ref(context.intent_branch or "")
    return bool(context.intent_data.get("parent_intent_id")) or is_child_plan_branch(intent_prefix)


def _refuse_child_intent_amendment(context: Any, changed_fields: Sequence[str]) -> None:
    changed = [name for name in _GOAL_FIELDS if name in changed_fields]
    if not changed or not _is_sub_intent_flow(context):
        return
    raise CliRefusal(
        f"Error: the amendment changes the field(s) {', '.join(changed)} of the sub-intent flow on "
        f"'{context.intent_branch}'. A sub-intent's plan is cut from its parent's plan, so it cannot be re-planned "
        f"in place, and the plan written before the amendment must not be adopted. {_NOTHING_WRITTEN} Amend the "
        "parent intent, or start a fresh flow for the amended sub-intent."
    )


def _probe_failure_refusal(failure: Exception, branch: str) -> CliRefusal:
    return CliRefusal(
        f"Error: {failure}, so the engine cannot tell whether the plan branch '{branch}' of this flow can be "
        f"amended in place, and it never falls back to the plan written before the amendment. {_NOTHING_WRITTEN} "
        "Repair the repository and run the same command again, or start a fresh flow."
    )


def _refuse_unusable_plan_branch(context: Any) -> None:
    branch = str(context.plan_branch)
    try:
        presence = _probe_plan_branch(context.target_worktree or ".", branch)
    except _PlanBranchProbeError as exc:
        raise _probe_failure_refusal(exc, branch) from exc
    if presence is _PlanBranchPresence.LOCAL_ONLY:
        raise CliRefusal(
            f"Error: the plan branch '{branch}' recorded in the checkpoint exists only locally; origin does not hold "
            f"it, and an amendment is applied in place on the published plan branch. {_NOTHING_WRITTEN} Publish it, "
            "or start a fresh flow."
        )
    if presence is _PlanBranchPresence.MISSING:
        raise CliRefusal(
            f"Error: the plan branch '{branch}' recorded in the checkpoint exists neither on origin nor locally, and "
            f"no older plan branch of this intent is adopted in its place. {_NOTHING_WRITTEN} Publish it, or start a "
            "fresh flow."
        )


def _epoch_of(stamp: Any) -> int | None:
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    try:
        return int(datetime.fromisoformat(stamp.strip().replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _changed_goal_fields(earlier: Mapping[str, Any], row: Mapping[str, Any]) -> list[str]:
    return [name for name in _GOAL_FIELDS if name in row and row.get(name) != earlier.get(name)]


def _intent_rows(repo_dir: str, intent_branch: str) -> list[dict[str, Any]]:
    ref = _resolve_branch_ref(repo_dir, intent_branch, prefer_remote=True)
    if ref is None:
        return []
    names = {from_branch_ref(intent_branch), intent_branch}
    return [row for row in read_merged_rows_at_ref(repo_dir, ref, "intents.jsonl") if row.get("branch") in names]


def _latest_goal_amendment(context: FlowContext) -> tuple[int, list[str]] | None:
    try:
        rows = _intent_rows(context.target_worktree, context.intent_branch or "")
    except _LEDGER_READ_ERRORS as exc:
        context.log(f"Stage 2: could not read the intent amendments on '{context.intent_branch}' ({exc}).")
        return None
    latest: tuple[int, list[str]] | None = None
    for earlier, row in itertools.pairwise(rows):
        changed = _changed_goal_fields(earlier, row) if row.get("status") == "amended" else []
        epoch = _epoch_of(row.get("amended_at") or row.get("created_at"))
        if changed and epoch is not None:
            latest = (epoch, changed)
    return _pending_dry_run_amendment(context, rows) or latest


def _pending_dry_run_amendment(context: FlowContext, rows: Sequence[Mapping[str, Any]]) -> tuple[int, list[str]] | None:
    if not (context.dry_run and context.intent_amended and rows):
        return None
    # why: a dry run records no amendment row, so the amended intent it carries stands in for the row a real run writes
    changed = _changed_goal_fields(rows[-1], context.intent_data)
    return (int(time.time()), changed) if changed else None


def _plan_written_epoch(repo_dir: str, branch: str, ref: str) -> int:
    rows = [row for row in read_merged_rows_at_ref(repo_dir, ref, "plans.jsonl") if is_row_of_plan(row, branch)]
    if written := [epoch for epoch in (_epoch_of(row.get("created_at")) for row in rows) if epoch is not None]:
        return max(written)
    parsed = parse_stage_id(split_plan_branch(branch)[1])
    return parsed.epoch if parsed is not None else 0


def _predating_plan_branches(context: FlowContext, candidates: Sequence[tuple[str, str]]) -> set[str]:
    if not candidates or (amendment := _latest_goal_amendment(context)) is None:
        return set()
    amended_at, fields = amendment
    predating: set[str] = set()
    for branch, ref in candidates:
        # why: a plan written in the same second as the amendment may predate it, so the tie is not adopted
        if _plan_written_epoch(context.target_worktree, branch, ref) <= amended_at:
            amended = ", ".join(fields)
            context.log(f"Stage 2: plan branch '{branch}' predates the amendment of {amended} and is not adopted.")
            predating.add(branch)
    return predating
