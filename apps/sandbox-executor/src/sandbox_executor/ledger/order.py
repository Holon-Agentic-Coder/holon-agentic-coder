from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

_EARLIEST = datetime.min.replace(tzinfo=UTC)
_UTC_Z_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def parse_created_at(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def interleave_by_instant[T](
    kept: Sequence[T], kept_instants: Sequence[datetime | None], incoming: Sequence[tuple[datetime, T]]
) -> list[T]:
    running_max: list[datetime] = []
    high = _EARLIEST
    for instant in kept_instants:
        high = max(high, instant or _EARLIEST)
        running_max.append(high)
    slots: defaultdict[int, list[tuple[datetime, int, T]]] = defaultdict(list)
    for index, (instant, item) in enumerate(incoming):
        slots[bisect_right(running_max, instant)].append((instant, index, item))
    merged: list[T] = []
    for position in range(len(kept) + 1):
        merged.extend(item for _instant, _index, item in sorted(slots[position], key=lambda entry: entry[:2]))
        if position < len(kept):
            merged.append(kept[position])
    return merged


def merge_by_instant(canonical_rows: list[dict[str, Any]], fragment_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    timed: list[tuple[datetime, dict[str, Any]]] = []
    untimed: list[dict[str, Any]] = []
    for row in fragment_rows:
        instant = parse_created_at(row.get("created_at"))
        if instant is None:
            untimed.append(row)
        else:
            timed.append((instant, row))
    canonical_instants = [parse_created_at(row.get("created_at")) for row in canonical_rows]
    return interleave_by_instant(canonical_rows, canonical_instants, timed) + untimed


def utc_now_z() -> str:
    instant = datetime.now(UTC)
    return instant.strftime(_UTC_Z_FORMAT)


def to_utc_z(value: object) -> str | None:
    instant = parse_created_at(value)
    return None if instant is None else instant.astimezone(UTC).strftime(_UTC_Z_FORMAT)
