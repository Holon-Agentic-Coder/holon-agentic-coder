from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.slot_table import SlotRow

GATE_FILE_NAME = "_slot_gates.json"
_GATE_KEYS = frozenset({"closed", "all"})


class SlotGateError(ValueError):
    pass


@dataclass(frozen=True)
class SlotGate:
    closed: frozenset[str]
    all_closed: bool


def _gate_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / GATE_FILE_NAME


def _parse_gate(path: Path, raw: Any) -> SlotGate:
    if not isinstance(raw, dict) or set(raw) != _GATE_KEYS:
        raise SlotGateError(f"slot gate {path}: expected exactly the keys {sorted(_GATE_KEYS)}")
    closed = raw["closed"]
    if not isinstance(closed, list) or any(not isinstance(slot_id, str) for slot_id in closed):
        raise SlotGateError(f"slot gate {path}: 'closed' must be a list of slot ids, got {closed!r}")
    all_closed = raw["all"]
    if not isinstance(all_closed, bool):
        raise SlotGateError(f"slot gate {path}: 'all' must be a boolean, got {all_closed!r}")
    return SlotGate(closed=frozenset(closed), all_closed=all_closed)


def read_gate(state_dir: str | Path) -> SlotGate:
    path = _gate_path(state_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return SlotGate(closed=frozenset(), all_closed=False)
    except OSError as exc:
        raise SlotGateError(f"slot gate {path}: cannot be read ({exc})") from exc
    except UnicodeDecodeError as exc:
        raise SlotGateError(f"slot gate {path}: is not UTF-8 text ({exc})") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SlotGateError(f"slot gate {path}: is not valid JSON ({exc})") from exc
    return _parse_gate(path, raw)


def replace_state_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # why: a temp file in the same directory replaced in one step means a crash never exposes a half-written file
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False, prefix=f"{path.stem}.", suffix=".tmp"
    ) as handle:
        temp_path = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


def write_gate(state_dir: str | Path, gate: SlotGate) -> None:
    content = json.dumps({"closed": sorted(gate.closed), "all": gate.all_closed})
    replace_state_file(_gate_path(state_dir), content)


def close_slots(state_dir: str | Path, slot_ids: Iterable[str]) -> None:
    gate = read_gate(state_dir)
    write_gate(state_dir, SlotGate(closed=gate.closed | frozenset(slot_ids), all_closed=gate.all_closed))


def close_all_slots(state_dir: str | Path) -> None:
    gate = read_gate(state_dir)
    write_gate(state_dir, SlotGate(closed=gate.closed, all_closed=True))


def reopen_slots(state_dir: str | Path, slot_ids: Iterable[str]) -> None:
    gate = read_gate(state_dir)
    if gate.all_closed:
        raise SlotGateError(f"slot gate {_gate_path(state_dir)}: all slots are closed; reopen all first")
    write_gate(state_dir, SlotGate(closed=gate.closed - frozenset(slot_ids), all_closed=False))


def open_rows(rows: Iterable[SlotRow], state_dir: str | Path) -> tuple[SlotRow, ...]:
    gate = read_gate(state_dir)
    if gate.all_closed:
        return ()
    return tuple(row for row in rows if row.enabled and row.slot_id not in gate.closed)
