from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from sandbox_executor.orchestration.slot_launcher import LaunchedChild, SubprocessLauncher
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.static_launch_check import MAX_SLUG_LENGTH
from sandbox_executor.orchestration.work_queue import WorkEntry

IntentFiles = Callable[[WorkEntry], tuple[str, str]]
Spawn = Callable[..., subprocess.Popen[bytes]]

LAUNCH_INTENTS_DIR = "launch-intents"


@runtime_checkable
class CardLauncher(Protocol):
    def launch_card(self, row: SlotRow, entry: WorkEntry, child_env: dict[str, str]) -> LaunchedChild | None: ...


def _spawn_flow(argv: Sequence[str], env: dict[str, str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(list(argv), env=env)


def _read_intent(path: str) -> dict[str, Any] | None:
    try:
        intent = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return intent if isinstance(intent, dict) else None


class CardFlowLauncher(SubprocessLauncher):
    def __init__(
        self,
        target_worktree: str | Path,
        intent_files: IntentFiles,
        repo: str,
        state_dir: str | Path,
        spawn: Spawn = _spawn_flow,
    ) -> None:
        super().__init__()
        self._target_worktree = str(target_worktree)
        self._intent_files = intent_files
        self._repo = repo
        self._launch_intents_dir = Path(state_dir) / LAUNCH_INTENTS_DIR
        self._spawn = spawn

    def launch_card(self, row: SlotRow, entry: WorkEntry, child_env: dict[str, str]) -> LaunchedChild | None:
        # why: the slot id becomes the launched intent's slug, and a longer slug is one the engine refuses
        if len(row.slot_id) > MAX_SLUG_LENGTH:
            return None
        intent_path, coverage_path = self._intent_files(entry)
        launch_copy = self._write_launch_copy(row.slot_id, intent_path)
        if launch_copy is None:
            return None
        try:
            child = self._spawn(self.flow_argv(row, entry, launch_copy, coverage_path), child_env)
        except OSError:
            return None
        self._children[row.slot_id] = child
        return LaunchedChild(poll=child.poll)

    def flow_argv(self, row: SlotRow, entry: WorkEntry, launch_copy: Path, coverage_path: str) -> list[str]:
        return [
            "holon",
            "flow",
            str(launch_copy),
            "--issue",
            f"{self._repo}#{entry.entry_id}",
            "--coverage",
            coverage_path,
            "--agent",
            row.agent,
            "--model",
            row.model,
            "--target-worktree",
            self._target_worktree,
        ]

    def _write_launch_copy(self, slot_id: str, intent_path: str) -> Path | None:
        intent = _read_intent(intent_path)
        if intent is None:
            return None
        # why: the engine names its state file after the slug, so the slot id slug lets the orchestrator find it
        launch_copy = self._launch_intents_dir / f"{slot_id}.json"
        self._launch_intents_dir.mkdir(parents=True, exist_ok=True)
        launch_copy.write_text(json.dumps({**intent, "slug": slot_id}, indent=2), encoding="utf-8")
        return launch_copy
