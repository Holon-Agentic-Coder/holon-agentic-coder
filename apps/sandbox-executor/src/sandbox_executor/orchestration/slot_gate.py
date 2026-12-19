from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.slot_table import SlotRow, enabled_rows

GATE_FILE_NAME = "_slot_gates.json"
_GATE_KEYS = frozenset({"closed", "all"})


class SlotGateError(ValueError):
    pass


@dataclass(frozen=True)
class _Gate:
    closed: frozenset[str]
    all_closed: bool


def _gate_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / GATE_FILE_NAME


def _parse_gate(path: Path, raw: Any) -> _Gate:
    if not isinstance(raw, dict) or set(raw) != _GATE_KEYS:
        raise SlotGateError(f"slot gate {path}: expected exactly the keys {sorted(_GATE_KEYS)}")
    closed = raw["closed"]
    if not isinstance(closed, list) or any(not isinstance(slot_id, str) for slot_id in closed):
        raise SlotGateError(f"slot gate {path}: 'closed' must be a list of slot ids, got {closed!r}")
    all_closed = raw["all"]
    if not isinstance(all_closed, bool):
        raise SlotGateError(f"slot gate {path}: 'all' must be a boolean, got {all_closed!r}")
    return _Gate(closed=frozenset(closed), all_closed=all_closed)


def _read_gate(state_dir: str | Path) -> _Gate:
    path = _gate_path(state_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _Gate(closed=frozenset(), all_closed=False)
    except OSError as exc:
        raise SlotGateError(f"slot gate {path}: cannot be read ({exc})") from exc
    except UnicodeDecodeError as exc:
        raise SlotGateError(f"slot gate {path}: is not UTF-8 text ({exc})") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SlotGateError(f"slot gate {path}: is not valid JSON ({exc})") from exc
    return _parse_gate(path, raw)


def _write_gate(state_dir: str | Path, gate: _Gate) -> None:
    directory = Path(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    content = json.dumps({"closed": sorted(gate.closed), "all": gate.all_closed})
    # why: a temp file in the same directory replaced in one step means a crash never exposes a half-written gate
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=directory, delete=False, prefix="_slot_gates.", suffix=".tmp"
    ) as handle:
        temp_path = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temp_path, _gate_path(directory))
        finally:
            temp_path.unlink(missing_ok=True)


def closed_slot_ids(state_dir: str | Path) -> frozenset[str]:
    return _read_gate(state_dir).closed


def is_all_closed(state_dir: str | Path) -> bool:
    return _read_gate(state_dir).all_closed


def close_slots(state_dir: str | Path, slot_ids: Iterable[str]) -> None:
    gate = _read_gate(state_dir)
    _write_gate(state_dir, _Gate(closed=gate.closed | frozenset(slot_ids), all_closed=gate.all_closed))


def close_all_slots(state_dir: str | Path) -> None:
    gate = _read_gate(state_dir)
    _write_gate(state_dir, _Gate(closed=gate.closed, all_closed=True))


def reopen_slots(state_dir: str | Path, slot_ids: Iterable[str]) -> None:
    gate = _read_gate(state_dir)
    if gate.all_closed:
        raise SlotGateError(f"slot gate {_gate_path(state_dir)}: all slots are closed; reopen all first")
    _write_gate(state_dir, _Gate(closed=gate.closed - frozenset(slot_ids), all_closed=False))


def reopen_all_slots(state_dir: str | Path) -> None:
    _write_gate(state_dir, _Gate(closed=frozenset(), all_closed=False))


def open_rows(rows: Iterable[SlotRow], state_dir: str | Path) -> tuple[SlotRow, ...]:
    gate = _read_gate(state_dir)
    if gate.all_closed:
        return ()
    return tuple(row for row in enabled_rows(rows) if row.slot_id not in gate.closed)
