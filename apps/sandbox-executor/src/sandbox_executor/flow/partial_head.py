from __future__ import annotations

import re

from sandbox_executor.flow.git_refs import _latest_execution_summary
from sandbox_executor.flow.shallow_wrapper_helpers import execution_id_of
from sandbox_executor.git import EMPTY_DIFF_STATUS
from sandbox_executor.ledger import read_merged_rows_at_ref

# why: the executor entrypoint historically writes "failure" while guard rows write "failed"; both mean failure.
FAILED_EXECUTION_STATUSES: frozenset[str] = frozenset({"failed", "failure"})

_EXECUTION_SEQ = re.compile(r"/E-(\d+)-[^/]+/_$")


def _execution_seq(branch: str) -> int:
    match = _EXECUTION_SEQ.search(branch)
    return int(match.group(1)) if match else -1


def failed_partial_head(repo_dir: str, ref: str, execution_id: str) -> str | None:
    row = _latest_execution_summary(read_merged_rows_at_ref(repo_dir, ref, "executions.jsonl"), execution_id, ref) or {}
    partial_head = row.get("partial_head")
    # why: an empty-diff row can carry salvaged partial work just like a failure row.
    if row.get("status") in ("failure", EMPTY_DIFF_STATUS) and isinstance(partial_head, str) and partial_head:
        return partial_head
    return None


def _has_summary_row(repo_dir: str, ref: str, execution_id: str) -> bool:
    rows = read_merged_rows_at_ref(repo_dir, ref, "executions.jsonl")
    return _latest_execution_summary(rows, execution_id, ref) is not None


def _newest_partial_head(repo_dir: str, branches: set[str]) -> tuple[str, str] | None:
    for branch in sorted(branches, key=_execution_seq, reverse=True):
        execution_id = execution_id_of(branch)
        head = failed_partial_head(repo_dir, f"refs/remotes/origin/{branch}", execution_id)
        if head:
            return branch, head
    return None
