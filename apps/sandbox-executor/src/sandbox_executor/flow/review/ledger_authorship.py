from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.out_of_touch_set_evidence import CORRECTION_RECORDED_BY
from sandbox_executor.plan_ledger_agent_edit import (
    CANONICAL_PLAN_LEDGER,
    PENDING_PLAN_LEDGER_DIR,
    _git_text,
    _worktree_text,
    plan_ledger_rows,
)
from sandbox_executor.touch_set import TouchSet, entry_matches

# why: process-wide so the record never enters the checkpointed review state; a digest names only an engine row.
_ENGINE_PLAN_ROW_DIGESTS: set[str] = set()


def _row_digest(row: Any) -> str | None:
    if not isinstance(row, dict):
        return None
    # why: the ledger router stamps created_at on a row that lacks one, so the digest leaves it out.
    canonical = json.dumps({key: value for key, value in row.items() if key != "created_at"}, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_engine_line(line: str) -> bool:
    try:
        digest = _row_digest(json.loads(line))
    except ValueError:
        return False
    return digest is not None and digest in _ENGINE_PLAN_ROW_DIGESTS


def _foreign_plan_ledger_paths(repo_dir: str, pending: Sequence[str]) -> list[str]:
    foreign: list[str] = []
    for path in pending:
        if path != CANONICAL_PLAN_LEDGER and not path.startswith(f"{PENDING_PLAN_LEDGER_DIR}/"):
            continue
        committed = plan_ledger_rows(_git_text(repo_dir, f"HEAD:{path}"))
        current = plan_ledger_rows(_worktree_text(repo_dir, path))
        added, removed = current - committed, committed - current
        if removed or not all(_is_engine_line(line) for line in added):
            foreign.append(path)
    return foreign


def _decided_against_entries(context: FlowContext, plan_branch: str, prior_tip: str) -> tuple[Any, ...]:
    # why: deferred so entrypoint.review_loop never loads flow.stages at import time.
    from sandbox_executor.flow.stages.recorded_touch_sets import _ranked_touch_set_at_ref, _resolve_branch_ref

    repo_dir = context.target_worktree
    refs = dict.fromkeys(ref for ref in (prior_tip, _resolve_branch_ref(repo_dir, plan_branch)) if ref)
    ranked = [found for ref in refs if (found := _ranked_touch_set_at_ref(repo_dir, ref, plan_branch)) is not None]
    return max(ranked, key=lambda found: found[0])[1].entries if ranked else ()


def _record_review_widening(context: FlowContext, row: dict[str, Any], pushed_sha: str) -> str | None:
    # why: deferred so entrypoint.review_loop never loads flow.stages at import time.
    from sandbox_executor.flow.stages.recorded_touch_sets import _effective_plan_branch, _record_host_widening

    plan_branch = _effective_plan_branch(context)
    widened = TouchSet.from_row(row.get("touch_set"))
    if not plan_branch or widened is None or row.get("correction_recorded_by") != CORRECTION_RECORDED_BY:
        return None
    known = _decided_against_entries(context, plan_branch, f"{pushed_sha}^")
    paths = [entry.path for entry in widened.entries if not any(entry_matches(item, entry.path) for item in known)]
    return _record_host_widening(context, plan_branch, paths, f"review widening of {row.get('plan_id') or plan_branch}")


def _record_engine_plan_row(context: FlowContext, row: dict[str, Any], pushed_sha: str) -> None:
    _ENGINE_PLAN_ROW_DIGESTS.add(str(_row_digest(row)))
    error = _record_review_widening(context, row, pushed_sha)
    if error is not None:
        context.log(f"Warning: {error}; the scope gate will not see this widening.")


def _engine_authored_ledger_paths(
    repo_dir: str, pending: Sequence[str], log: Callable[[str], None] | None
) -> list[str]:
    foreign = _foreign_plan_ledger_paths(repo_dir, pending)
    if foreign and log:
        log(f"[Review Loop] Left plans ledger change(s) the engine did not write unstaged: {', '.join(foreign)}.")
    return [path for path in pending if path not in foreign]
