from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sandbox_executor.redaction import redact_agent_secrets

_MAX_LOGGED_PRE_EXISTING_FAILURES = 5
# why: the excerpt rides a log line and the executions ledger, so it stays bounded to its tail.
_MAX_EXCERPT_CHARS = 2000
_MAX_NAMED_IDS = 5
_LOCAL_TEST_EXCERPT_KEY = "local_test_excerpt"


def _pre_existing_detail(rate: float | None, ids: Sequence[str]) -> str:
    named = ", ".join(ids[:_MAX_LOGGED_PRE_EXISTING_FAILURES])
    unnamed = len(ids) - _MAX_LOGGED_PRE_EXISTING_FAILURES
    more = f" (+{unnamed} more)" if unnamed > 0 else ""
    return f"rate {rate}, failed=False; {len(ids)} failure(s) pre-existing on the base and not blocking: {named}{more}"


# why: the measurement arrives untyped because importing entrypoint here would grow the flow->entrypoint cycle edge.
def measured_failure_excerpt(measurement: Any) -> str:
    output = str(getattr(measurement, "full_output", "") or getattr(measurement, "output_excerpt", "") or "")
    # why: full_output is unredacted raw test output, so sweep it before the excerpt can ride logs and ledgers.
    return redact_agent_secrets(output.strip())[-_MAX_EXCERPT_CHARS:]


def failing_test_node_ids(ci_status: dict[str, Any]) -> tuple[str, ...]:
    failure = ci_status.get("test_failure")
    raw_ids = failure.get("failing_ids") if isinstance(failure, dict) else None
    if not isinstance(raw_ids, Sequence) or isinstance(raw_ids, (str, bytes)):
        return ()
    cleaned = (node_id.strip() for node_id in raw_ids if isinstance(node_id, str) and node_id.strip())
    return tuple(cleaned)[:_MAX_NAMED_IDS]


def local_test_excerpt(ci_status: dict[str, Any], measured_output: str = "") -> str:
    named = ", ".join(failing_test_node_ids(ci_status))
    output = measured_output.strip() or str(ci_status.get(_LOCAL_TEST_EXCERPT_KEY) or "")
    parts = [part for part in (f"failing: {named}" if named else "", output) if part]
    return "; ".join(parts)


def attach_local_test_excerpt(ci_status: dict[str, Any], excerpt: str) -> None:
    if excerpt.strip():
        ci_status[_LOCAL_TEST_EXCERPT_KEY] = excerpt
