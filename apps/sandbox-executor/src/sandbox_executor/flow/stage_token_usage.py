from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

_RUNNER_USAGE_FIELDS: tuple[str, ...] = ("input_tokens", "output_tokens", "cached_tokens")


class _UsageContext(Protocol):
    token_usage: dict[str, Any]


def usage_of_summary_row(row: Mapping[str, Any] | None) -> dict[str, int]:
    if row is None:
        return {}
    return {
        field: row[field]
        for field in _RUNNER_USAGE_FIELDS
        if isinstance(count := row.get(field), int) and not isinstance(count, bool)
    }


def record_runner_usage(
    context: _UsageContext, stage_name: str, execution_id: str, row: Mapping[str, Any] | None
) -> None:
    usage = usage_of_summary_row(row)
    if usage:
        context.token_usage[f"{stage_name}:{execution_id}"] = usage
