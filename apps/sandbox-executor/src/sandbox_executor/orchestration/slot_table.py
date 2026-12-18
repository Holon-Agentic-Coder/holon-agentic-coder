from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

RUNNER_CLASSES = frozenset({"local", "hosted"})
ROW_FIELDS = frozenset(
    {"slot_id", "agent", "model", "runner_class", "env_var_names", "enabled", "max_cpu_load", "min_free_memory_mb"}
)
# why: slot_ids become lease file names on shared hosts, so the table reuses the token rule watch_slots enforces
_SAFE_SLOT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


class SlotTableError(ValueError):
    pass


@dataclass(frozen=True)
class SlotRow:
    slot_id: str
    agent: str
    model: str
    runner_class: str
    env_var_names: tuple[str, ...]
    enabled: bool
    max_cpu_load: float | None = None
    min_free_memory_mb: float | None = None


def _reject(table_path: Path, slot_id: str, field: str, message: str) -> NoReturn:
    raise SlotTableError(f"slot table {table_path}: slot {slot_id!r} field {field!r}: {message}")


def _require_string(table_path: Path, row: dict[str, Any], slot_id: str, field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value:
        _reject(table_path, slot_id, field, f"must be a non-empty string, got {value!r}")
    return value


def _optional_number(table_path: Path, row: dict[str, Any], slot_id: str, field: str) -> float | None:
    value = row.get(field)
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        _reject(table_path, slot_id, field, f"must be a non-negative number, got {value!r}")
    return float(value)


def _parse_env_names(table_path: Path, row: dict[str, Any], slot_id: str) -> tuple[str, ...]:
    value = row.get("env_var_names", [])
    if not isinstance(value, list) or any(not isinstance(name, str) or not _ENV_NAME.fullmatch(name) for name in value):
        _reject(table_path, slot_id, "env_var_names", f"must be a list of plain names, got {value!r}")
    return tuple(value)


def _parse_row(table_path: Path, index: int, row: Any) -> SlotRow:
    if not isinstance(row, dict):
        raise SlotTableError(f"slot table {table_path}: row {index} must be an object, got {type(row).__name__}")
    unknown = sorted(set(row) - ROW_FIELDS)
    if unknown:
        raise SlotTableError(f"slot table {table_path}: row {index} has unknown keys {unknown}")
    slot_id = row.get("slot_id")
    if not isinstance(slot_id, str) or not slot_id:
        _reject(table_path, str(slot_id), "slot_id", "must be a non-empty string")
    if not _SAFE_SLOT_ID.fullmatch(slot_id):
        _reject(table_path, slot_id, "slot_id", f"unsafe token {slot_id!r}")
    agent = _require_string(table_path, row, slot_id, "agent")
    model = _require_string(table_path, row, slot_id, "model")
    runner_class = _require_string(table_path, row, slot_id, "runner_class")
    if runner_class not in RUNNER_CLASSES:
        _reject(table_path, slot_id, "runner_class", f"must be one of {sorted(RUNNER_CLASSES)}, got {runner_class!r}")
    enabled = row.get("enabled", True)
    if not isinstance(enabled, bool):
        _reject(table_path, slot_id, "enabled", f"must be a boolean, got {enabled!r}")
    return SlotRow(
        slot_id=slot_id,
        agent=agent,
        model=model,
        runner_class=runner_class,
        env_var_names=_parse_env_names(table_path, row, slot_id),
        enabled=enabled,
        max_cpu_load=_optional_number(table_path, row, slot_id, "max_cpu_load"),
        min_free_memory_mb=_optional_number(table_path, row, slot_id, "min_free_memory_mb"),
    )


def parse_slot_rows(table_path: Path, raw: Any) -> tuple[SlotRow, ...]:
    if not isinstance(raw, list):
        raise SlotTableError(f"slot table {table_path}: expected a JSON list of objects, got {type(raw).__name__}")
    rows = [_parse_row(table_path, index, row) for index, row in enumerate(raw)]
    seen: set[str] = set()
    for row in rows:
        if row.slot_id in seen:
            _reject(table_path, row.slot_id, "slot_id", "duplicate slot id in the table")
        seen.add(row.slot_id)
    return tuple(rows)


def load_slot_table(table_path: str | Path) -> tuple[SlotRow, ...]:
    path = Path(table_path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SlotTableError(f"slot table {path}: cannot be read ({exc})") from exc
    except json.JSONDecodeError as exc:
        raise SlotTableError(f"slot table {path}: is not valid JSON ({exc})") from exc
    return parse_slot_rows(path, raw)


def enabled_rows(rows: Iterable[SlotRow]) -> tuple[SlotRow, ...]:
    return tuple(row for row in rows if row.enabled)


def draining_slot_ids(rows: Iterable[SlotRow], running_slot_ids: Iterable[str]) -> frozenset[str]:
    declared = {row.slot_id for row in rows if row.enabled}
    return frozenset(slot for slot in running_slot_ids if slot not in declared)
