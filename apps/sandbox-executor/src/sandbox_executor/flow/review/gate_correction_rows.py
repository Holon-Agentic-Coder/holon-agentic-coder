from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs_ledger import _parse_ledger_revision
from sandbox_executor.git import run_git
from sandbox_executor.git_ref_helpers import _resolve_branch_ref
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.out_of_touch_set_evidence import ExcludedEntry, excluded_intent_entries, exclusion_refusal
from sandbox_executor.plan_ledger_agent_edit import PLAN_LEDGER_NAME
from sandbox_executor.plan_paths import bare_branch, is_row_of_plan
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, normalise_touch_path

_WILDCARD_CHARACTERS = frozenset("*?[")
_MALFORMED_ROW_FAILURES = (ValueError, TypeError, KeyError, AttributeError, OSError)


@dataclass(frozen=True)
class _RankedPlanRow:
    revision: int
    row: dict[str, Any]

    @property
    def entries(self) -> tuple[TouchSetEntry, ...]:
        parsed = TouchSet.from_row(self.row.get("touch_set"))
        return parsed.entries if parsed is not None else ()


@dataclass(frozen=True)
class _CorrectionCandidate:
    repo_dir: str
    plan_branch: str
    head_sha: str
    plan_revision: int
    resolved: tuple[TouchSetEntry, ...]


def _winning_plan_row(repo_dir: str, ref: str, plan_branch: str) -> _RankedPlanRow | None:
    # why: lazy import keeps entrypoint.review_loop from loading flow.stages at import time.
    from sandbox_executor.flow.stages.touch_set_guard import _is_replan_row_for_plan

    best: tuple[tuple[int, int], dict[str, Any]] | None = None
    for index, row in enumerate(read_merged_rows_at_ref(repo_dir, ref, PLAN_LEDGER_NAME)):
        if not _is_replan_row_for_plan(row, plan_branch) or TouchSet.from_row(row.get("touch_set")) is None:
            continue
        rank = (_parse_ledger_revision(row), index)
        if best is None or rank > best[0]:
            best = (rank, row)
    return None if best is None else _RankedPlanRow(best[0][0], best[1])


def _plan_branch_row(repo_dir: str, plan_branch: str) -> _RankedPlanRow | None:
    plan_ref = _resolve_branch_ref(repo_dir, plan_branch)
    return _winning_plan_row(repo_dir, plan_ref, plan_branch) if plan_ref else None


def _identity_refusal(row: dict[str, Any], plan_branch: str) -> str | None:
    if not str(row.get("plan_id") or "").strip():
        return "no own plan branch"
    if not is_row_of_plan(row, plan_branch):
        return "not a row of this plan"
    recorded = str(row.get("plan_branch") or "").strip()
    if recorded and bare_branch(recorded) != bare_branch(plan_branch):
        return "own plan branch names another plan"
    return None


def _is_directory_at(repo_dir: str, head_sha: str, path: str) -> bool:
    res = run_git(["cat-file", "-t", f"{head_sha}:{path}"], cwd=repo_dir, check=False)
    return res.returncode == 0 and isinstance(res.stdout, str) and res.stdout.strip() == "tree"


def _entry_refusal(candidate: _CorrectionCandidate, raw: str, excluded: Sequence[ExcludedEntry]) -> str | None:
    path = normalise_touch_path(raw)
    if not path or any(char in _WILDCARD_CHARACTERS for char in path):
        return f"wildcard entry {raw}"
    if path.endswith("/") or _is_directory_at(candidate.repo_dir, candidate.head_sha, path):
        return f"directory entry {raw}"
    exclusion = exclusion_refusal(path, excluded)
    return None if exclusion is None else f"excluded by intent: {exclusion}"


def _touch_set_refusal(context: FlowContext, candidate: _CorrectionCandidate, row: dict[str, Any]) -> str | None:
    excluded = excluded_intent_entries(context.intent_data)
    for item in row["touch_set"]:
        raw = item if isinstance(item, str) else item["path"]
        if (reason := _entry_refusal(candidate, raw, excluded)) is not None:
            return reason
    return None


def _correction_refusal(context: FlowContext, candidate: _CorrectionCandidate) -> str | None:
    winner = _winning_plan_row(candidate.repo_dir, candidate.head_sha, candidate.plan_branch)
    if winner is None:
        return "no plan row at the reviewed head"
    identity = _identity_refusal(winner.row, candidate.plan_branch)
    if identity is not None:
        return identity
    if winner.revision <= candidate.plan_revision:
        return "revision not above plan branch"
    entry = _touch_set_refusal(context, candidate, winner.row)
    if entry is not None:
        return entry
    return None if winner.entries == candidate.resolved else "entries differ from resolved set"


def _execution_correction_refusal(context: FlowContext, candidate: _CorrectionCandidate) -> str | None:
    try:
        return _correction_refusal(context, candidate)
    except _MALFORMED_ROW_FAILURES as exc:
        return f"malformed row: {type(exc).__name__}"


def _vetted_plan_entries(
    context: FlowContext, repo_dir: str, plan_branch: str, head_sha: str, resolved: tuple[TouchSetEntry, ...]
) -> tuple[TouchSetEntry, ...]:
    try:
        plan_row = _plan_branch_row(repo_dir, plan_branch)
    except _MALFORMED_ROW_FAILURES as exc:
        context.log(f"Scope gate: could not read plan-branch plan row (malformed row: {type(exc).__name__})")
        return ()
    plan_entries = plan_row.entries if plan_row is not None else ()
    if resolved == plan_entries:
        return resolved
    plan_revision = plan_row.revision if plan_row is not None else 0
    candidate = _CorrectionCandidate(repo_dir, plan_branch, head_sha, plan_revision, resolved)
    reason = _execution_correction_refusal(context, candidate)
    if reason is None:
        return resolved
    context.log(f"Scope gate: ignored execution-branch plan row ({reason})")
    return plan_entries
