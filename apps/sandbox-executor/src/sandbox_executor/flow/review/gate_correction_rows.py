from __future__ import annotations

from typing import TYPE_CHECKING

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs_ledger import _parse_ledger_revision
from sandbox_executor.git import run_git
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.plan_ledger_agent_edit import PLAN_LEDGER_NAME
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, entry_matches, normalise_touch_path

if TYPE_CHECKING:
    from sandbox_executor.flow.stages.recorded_touch_sets import _RecordedTouchSet

_WILDCARD_CHARACTERS = frozenset("*?[")
_MALFORMED_ROW_FAILURES = (ValueError, TypeError, KeyError, AttributeError, OSError)


def _is_directory_at(repo_dir: str, head_sha: str, path: str) -> bool:
    res = run_git(["cat-file", "-t", f"{head_sha}:{path}"], cwd=repo_dir, check=False)
    return res.returncode == 0 and isinstance(res.stdout, str) and res.stdout.strip() == "tree"


def _addition_refusal(context: FlowContext, repo_dir: str, head_sha: str, raw: str) -> str | None:
    # why: lazy import keeps entrypoint.review_loop from loading flow.stages at import time.
    from sandbox_executor.flow.stages.excluded_retry_support import _context_excluded_refusals

    path = normalise_touch_path(raw)
    if not path or any(char in _WILDCARD_CHARACTERS for char in path):
        return f"wildcard entry {raw}"
    if raw.endswith("/") or _is_directory_at(repo_dir, head_sha, path):
        return f"directory entry {raw}"
    exclusion = _context_excluded_refusals(context, [path]).get(path)
    return None if exclusion is None else f"excluded by intent: {exclusion}"


def _highest_head_row_entries(repo_dir: str, head_sha: str, plan_branch: str) -> tuple[TouchSetEntry, ...]:
    # why: lazy import keeps entrypoint.review_loop from loading flow.stages at import time.
    from sandbox_executor.flow.stages.recorded_touch_sets import _is_replan_row_for_plan

    best: tuple[int, tuple[TouchSetEntry, ...]] | None = None
    for row in read_merged_rows_at_ref(repo_dir, head_sha, PLAN_LEDGER_NAME):
        parsed = TouchSet.from_row(row.get("touch_set")) if _is_replan_row_for_plan(row, plan_branch) else None
        if parsed is not None and (best is None or _parse_ledger_revision(row) >= best[0]):
            best = (_parse_ledger_revision(row), parsed.entries)
    return () if best is None else best[1]


def _log_unrecorded_head_rows(
    context: FlowContext, repo_dir: str, head_sha: str, plan_branch: str, allowed: tuple[TouchSetEntry, ...]
) -> None:
    try:
        head_entries = _highest_head_row_entries(repo_dir, head_sha, plan_branch)
    except _MALFORMED_ROW_FAILURES as exc:
        context.log(f"Scope gate: ignored execution-branch plan row (malformed row: {type(exc).__name__})")
        return
    unrecorded = [entry.path for entry in head_entries if not any(entry_matches(e, entry.path) for e in allowed)]
    if unrecorded:
        context.log(f"Scope gate: ignored execution-branch plan row (not host-recorded): {', '.join(unrecorded)}")


def _vetted_widening(
    context: FlowContext, repo_dir: str, head_sha: str, recorded: _RecordedTouchSet, plan_branch: str
) -> tuple[TouchSetEntry, ...]:
    accepted = recorded.accepted.entries if recorded.accepted is not None else ()
    kept: list[TouchSetEntry] = list(accepted)
    for raw in recorded.widened:
        if any(entry_matches(entry, raw) for entry in kept):
            continue
        refusal = _addition_refusal(context, repo_dir, head_sha, raw)
        if refusal is None:
            kept.append(TouchSetEntry(normalise_touch_path(raw)))
        else:
            context.log(f"Scope gate: refused host-recorded widening of {recorded.plan_id} ({refusal})")
    vetted = tuple(kept)
    _log_unrecorded_head_rows(context, repo_dir, head_sha, plan_branch, vetted)
    return vetted
