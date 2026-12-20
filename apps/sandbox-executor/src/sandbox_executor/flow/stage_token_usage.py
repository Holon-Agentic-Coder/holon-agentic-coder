from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

_RUNNER_USAGE_FIELDS: tuple[str, ...] = ("input_tokens", "output_tokens", "cached_tokens")


class _UsageContext(Protocol):
    token_usage: dict[str, Any]


def _is_integer_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def usage_of_summary_row(row: Mapping[str, Any] | None) -> dict[str, int]:
    if row is None:
        return {}
    return {field: row[field] for field in _RUNNER_USAGE_FIELDS if _is_integer_count(row.get(field))}


def record_runner_usage(
    context: _UsageContext, stage_name: str, execution_id: str, row: Mapping[str, Any] | None
) -> None:
    usage = usage_of_summary_row(row)
    if usage:
        context.token_usage[f"{stage_name}:{execution_id}"] = usage
