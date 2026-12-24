from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import _append_ledger_row
from sandbox_executor.ledger import generate_action_id
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.resolver_result import TEST_RUN_ENTRY_SOURCES, TEST_RUNS_KEY

_SECONDS_DECIMALS = 3
_ROW_ACTION = "parent_sync_retest"


@dataclass(frozen=True)
class _RetestAttempt:
    source: str
    mode: str
    seconds: float
    error: str | None = None

    def __post_init__(self) -> None:
        if self.source not in TEST_RUN_ENTRY_SOURCES:
            raise ValueError(f"unknown test run source: {self.source}")


@dataclass(frozen=True)
class _ParentSyncRetest:
    slug: str
    synced_head: str
    attempts: Sequence[_RetestAttempt]
    failure: str | None


def _retest_line(slug: str, head: str, attempt: _RetestAttempt) -> str:
    error = f", error {redact_agent_secrets(attempt.error)}" if attempt.error else ""
    return (
        f"Stage 3: sub-intent '{slug}' parent-sync re-test on {head}: source {attempt.source}, "
        f"test_mode={attempt.mode}, test_seconds={attempt.seconds:.{_SECONDS_DECIMALS}f}{error}."
    )


def _entry(attempt: _RetestAttempt) -> dict[str, Any]:
    return {
        "source": attempt.source,
        "test_mode": attempt.mode,
        "test_seconds": round(attempt.seconds, _SECONDS_DECIMALS),
    }


def _retest_row(payload: Mapping[str, Any], retest: _ParentSyncRetest) -> dict[str, Any]:
    *earlier, primary = retest.attempts
    # why: the row's pair is the process that decided the re-test; every earlier process is an entry of its own.
    row: dict[str, Any] = {
        "action_id": generate_action_id("ACT-TESTRUN"),
        # why: readers pick the parent execution's latest row by its id, so this row carries the id apart.
        "execution_id": f"PARENT-SYNC-TESTRUN-{int(time.time())}",
        "parent_execution_id": str(payload.get("execution_id") or ""),
        "action": _ROW_ACTION,
        "category": "code",
        "target": str(payload["plan_branch"]),
        "outcome": "blocked" if retest.failure else "success",
        "entry_type": "action",
        "sub_intent": retest.slug,
        "synced_head": retest.synced_head,
        "test_run_source": primary.source,
        **{key: value for key, value in _entry(primary).items() if key != "source"},
        TEST_RUNS_KEY: [_entry(attempt) for attempt in earlier],
        "labels": [_ROW_ACTION, "test-run"],
        "created_at": utc_now_z(),
    }
    if retest.failure:
        row["error_context"] = redact_agent_secrets(retest.failure)
    return row


# why: a row appended in the plan worktree would dirty it before the next sub-intent's checkout, so the row is
# why: committed to the parent execution branch through a throwaway ledger worktree, the way integration rows are.
def _record_parent_sync_retest(context: FlowContext, payload: Mapping[str, Any], retest: _ParentSyncRetest) -> None:
    for attempt in retest.attempts:
        context.log(_retest_line(retest.slug, retest.synced_head, attempt))
    exec_branch = str(payload.get("execution_branch") or "")
    if context.dry_run or not exec_branch or not retest.attempts:
        return
    row = _retest_row(payload, retest)
    if error := _append_ledger_row(context, exec_branch, "executions.jsonl", row, f"execute: record {_ROW_ACTION}"):
        context.log(f"Warning: could not record the parent-sync re-test row of sub-intent '{retest.slug}': {error}")
