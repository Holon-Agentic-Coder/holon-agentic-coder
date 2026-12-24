from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.resolver_result import TEST_RUN_ENTRY_SOURCES

_SECONDS_DECIMALS = 3


@dataclass(frozen=True)
class _RetestAttempt:
    source: str
    mode: str
    seconds: float
    error: str | None = None

    def __post_init__(self) -> None:
        if self.source not in TEST_RUN_ENTRY_SOURCES:
            raise ValueError(f"unknown test run source: {self.source}")


def _retest_line(slug: str, head: str, attempt: _RetestAttempt) -> str:
    error = f", error {redact_agent_secrets(attempt.error)}" if attempt.error else ""
    return (
        f"Stage 3: sub-intent '{slug}' parent-sync re-test on {head}: source {attempt.source}, "
        f"test_mode={attempt.mode}, test_seconds={attempt.seconds:.{_SECONDS_DECIMALS}f}{error}."
    )


# why: a ledger row appended here lands in the plan worktree, whose next checkout for the following sub-intent then
# why: refuses to overwrite it; until the children stage commits engine rows, each attempt is one flow log line.
def _log_parent_sync_retest(
    context: FlowContext, slug: str, synced_head: str, attempts: Sequence[_RetestAttempt]
) -> None:
    for attempt in attempts:
        context.log(_retest_line(slug, synced_head, attempt))
