from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Protocol, runtime_checkable

from sandbox_executor.orchestration.flow_exit import (
    LAUNCHING,
    LaunchedFlowState,
    confirm_launching,
    flow_state_path,
    launch_record_path,
    read_launch_state,
    record_launching,
    recorded_launch,
    slot_state_path,
)
from sandbox_executor.orchestration.slot_card_flows import (
    CardFlowEvidence,
    CardFlowPlaces,
    card_flow_evidence,
    content_fingerprint,
)
from sandbox_executor.orchestration.slot_card_flows import card_flow_slug as card_flow_slug
from sandbox_executor.orchestration.slot_card_moves import card_id_for_entry
from sandbox_executor.orchestration.slot_launch_captures import LAUNCH_STDERR_DIR as LAUNCH_STDERR_DIR
from sandbox_executor.orchestration.slot_launch_captures import bound_launch_captures, next_launch_capture
from sandbox_executor.orchestration.slot_launch_captures import newest_launch_capture as newest_launch_capture
from sandbox_executor.orchestration.slot_launch_env import state_mtime_ns
from sandbox_executor.orchestration.slot_launch_survival import launch_survived
from sandbox_executor.orchestration.slot_launcher import FlowLauncher, LaunchedChild, SubprocessLauncher
from sandbox_executor.orchestration.slot_resume import resume_argv, resume_checkpoint_or_refusal
from sandbox_executor.orchestration.slot_resume_parking import (
    launch_copy_with_amended_intent,
    launch_copy_with_target_branch,
    read_checkpoint_data,
    resume_stage_options,
)
from sandbox_executor.orchestration.slot_resume_records import (
    SLOT_RESUMES_FILE,
    ResumeRecordsUnreadable,
    checkpoint_lacks_drafted_intent,
    read_resume_records,
)
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry

IntentFiles = Callable[[WorkEntry], tuple[str, str]]
Spawn = Callable[..., subprocess.Popen[bytes]]

LAUNCH_INTENTS_DIR = "launch-intents"
_ENGINE_DEFAULT_TARGET_BRANCH = "main"


@dataclass(frozen=True)
class FlowTarget:
    worktree: Path
    flow_state_dir: Path
    state_path_of: Callable[[dict[str, Any]], Path]


@runtime_checkable
class CardLauncher(Protocol):
    def launch_card(self, row: SlotRow, entry: WorkEntry, child_env: dict[str, str]) -> LaunchedChild | None: ...


def start_child(
    launcher: FlowLauncher, row: SlotRow, entry: WorkEntry, child_env: dict[str, str]
) -> LaunchedChild | None:
    if isinstance(launcher, CardLauncher) and card_id_for_entry(entry.entry_id) is not None:
        return launcher.launch_card(row, entry, child_env)
    return launcher.launch(row, child_env)


def survived_launch(
    start: Callable[[], LaunchedChild | None], flow_state_dir: Path, slot_id: str, wait: Callable[[], None]
) -> bool:
    launch_record_path(flow_state_dir, slot_id, LAUNCHING).unlink(missing_ok=True)
    cardless_path = slot_state_path(flow_state_dir, slot_id)
    cardless_launch = LaunchedFlowState(cardless_path, state_mtime_ns(cardless_path))
    child = start()
    if child is None:
        return False
    wait()
    exit_code = child.poll()
    # why: an unchanged stamp means a stale terminal state from an earlier run, not the new flow's own
    flow_state = read_launch_state(recorded_launch(flow_state_dir, slot_id, LAUNCHING) or cardless_launch)
    survived = launch_survived(exit_code, flow_state, freshly_written=flow_state is not None)
    # why: a failed launch keeps the previous record, so the slot never points at a state file nobody will write
    if survived:
        confirm_launching(flow_state_dir, slot_id)
    return survived


def exit_unsettled(held_slots: set[str], flow_state_dir: Path, slot_id: str, launched_at: float) -> bool:
    launch = recorded_launch(flow_state_dir, slot_id)
    # why: a flow can outlive its slot lease, so a recorded launch counts as settled only once its state is kept
    if launch is not None and launch.settled_state is None:
        return True
    # why: the lease is released only after exit handling, so a held lease over a state written since the launch
    # why: is a flow a fresh --once process still has to settle, while an older state belongs to an earlier cycle
    state_written_at = state_mtime_ns(flow_state_path(flow_state_dir, slot_id)) / 1e9
    return slot_id in held_slots and state_written_at >= launched_at


def _read_intent(path: str) -> dict[str, Any] | None:
    try:
        intent = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return intent if isinstance(intent, dict) else None


def _launch_copy_title(intent: Mapping[str, Any]) -> str | None:
    raw_title = intent.get("title")
    if isinstance(raw_title, str) and raw_title.strip():
        return raw_title
    raw_description = intent.get("description")
    if isinstance(raw_description, str) and raw_description.strip():
        return raw_description.strip().splitlines()[0].strip()
    return None


def _with_launch_copy_title(intent: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(intent)
    title = _launch_copy_title(normalized)
    if title is not None:
        normalized["title"] = title
    else:
        normalized.pop("title", None)
    return normalized


class CardFlowLauncher(SubprocessLauncher):
    def __init__(
        self,
        target: FlowTarget,
        intent_files: IntentFiles,
        repo: str,
        state_dir: str | Path,
        spawn: Spawn = subprocess.Popen,
    ) -> None:
        super().__init__()
        self._target = target
        self._intent_files = intent_files
        self._repo = repo
        self._state_dir = Path(state_dir)
        self._launch_intents_dir = self._state_dir / LAUNCH_INTENTS_DIR
        self._launch_stderr_dir = self._state_dir / LAUNCH_STDERR_DIR
        self._resumes_path = self._state_dir / SLOT_RESUMES_FILE
        self._spawn = spawn

    def launch_card(self, row: SlotRow, entry: WorkEntry, child_env: dict[str, str]) -> LaunchedChild | None:
        slug = card_flow_slug(row.slot_id, entry.entry_id)
        try:
            capture_path = next_launch_capture(self._launch_stderr_dir, slug)
            # why: O_APPEND ensures in-place truncation by another pass leaves no sparse zero-byte gap on later writes
            with capture_path.open("ab") as launch_stderr:
                if entry.pick_class == RESUME_PICK_CLASS:
                    argv = self._recorded_resume_argv(row, entry, slug, launch_stderr)
                else:
                    argv = self._recorded_launch_argv(row, entry, slug)
                if argv is None:
                    bound_launch_captures(self._state_dir, protected=frozenset({capture_path}))
                    return None
                child = self._spawn(argv, env=child_env, stderr=launch_stderr)
        except OSError:
            return None
        sys.stderr.write(f"launch stderr slot={row.slot_id} card={entry.entry_id} path={capture_path.resolve()}\n")
        sys.stderr.flush()
        bound_launch_captures(self._state_dir, protected=frozenset({capture_path}))
        self._children[row.slot_id] = child
        return LaunchedChild(poll=child.poll)

    def existing_flow(
        self,
        entry: WorkEntry,
        launch_rows: Sequence[Mapping[str, Any]],
        has_record: bool,
        *,
        set_aside: frozenset[str] = frozenset(),
    ) -> CardFlowEvidence:
        drafted_intent = _read_intent(self._intent_files(entry)[0]) or {}
        target_branch = drafted_intent.get("target_branch") or _ENGINE_DEFAULT_TARGET_BRANCH
        places = CardFlowPlaces(
            self._launch_intents_dir,
            self._target.flow_state_dir,
            self._target.worktree,
            lambda slug: self._target.state_path_of({"slug": slug, "target_branch": target_branch}),
            set_aside,
        )
        return card_flow_evidence(entry.entry_id, places, launch_rows, drafted_intent.get("slug"), has_record)

    def hold_fingerprint(self, entry: WorkEntry, card_payload: Mapping[str, object] | None) -> str:
        card_body = card_payload.get("body", "") if card_payload is not None else None
        return content_fingerprint(entry, card_body, self._intent_files(entry))

    def _recorded_launch_argv(self, row: SlotRow, entry: WorkEntry, slug: str) -> list[str] | None:
        intent_path, coverage_path = self._intent_files(entry)
        intent = _read_intent(intent_path)
        if intent is None:
            return None
        # why: the engine records this target branch for an intent that names none, and it refuses a resume whose
        # why: intent file lacks a field its checkpoint records
        launched_intent = _with_launch_copy_title(
            {"target_branch": _ENGINE_DEFAULT_TARGET_BRANCH, **intent, "slug": slug}
        )
        launch_copy = self._write_launch_copy(launched_intent)
        record_launching(self._target.flow_state_dir, row.slot_id, self._target.state_path_of(launched_intent))
        return self.flow_argv(row, entry, launch_copy, coverage_path)

    def _recorded_resume_argv(
        self, row: SlotRow, entry: WorkEntry, slug: str, launch_stderr: IO[bytes]
    ) -> list[str] | None:
        launch_copy = self._launch_copy_path(slug)
        checkpoint = self._resume_checkpoint(row, entry, slug, launch_copy)
        if isinstance(checkpoint, str):
            launch_stderr.write(f"{checkpoint}\n".encode())
            return None
        checkpoint_data = read_checkpoint_data(checkpoint)
        raw_drafted_intent = _read_intent(self._intent_files(entry)[0])
        # why: matching the launch copy's title avoids dropping synthesised titles or spuriously amending blank ones
        drafted_intent = _with_launch_copy_title(raw_drafted_intent) if raw_drafted_intent is not None else None
        refusal = launch_copy_with_target_branch(
            launch_copy, checkpoint_data, _ENGINE_DEFAULT_TARGET_BRANCH, checkpoint
        )
        amended = refusal or launch_copy_with_amended_intent(launch_copy, drafted_intent)
        if isinstance(amended, str):
            launch_stderr.write(f"{amended}\n".encode())
            return None
        # why: stamping the settled halted state as stale makes the resumed flow's next state read as its own
        record_launching(self._target.flow_state_dir, row.slot_id, slot_state_path(checkpoint.parent, slug))
        # why: a resume that died before its checkpoint recorded the amendment left a launch copy that already holds it
        amend = amended or checkpoint_lacks_drafted_intent(drafted_intent, checkpoint_data)
        stage_options = (*resume_stage_options(checkpoint_data), *(("--amend-intent",) if amend else ()))
        return resume_argv(row, launch_copy, checkpoint, self._target.worktree, stage_options)

    def _resume_checkpoint(self, row: SlotRow, entry: WorkEntry, slug: str, launch_copy: Path) -> Path | str:
        try:
            record = read_resume_records(self._resumes_path).get(entry.entry_id)
        except ResumeRecordsUnreadable as exc:
            return f"resume refused: {exc}"
        recorded_checkpoint = record.checkpoint if record is not None else ""
        launch = recorded_launch(self._target.flow_state_dir, row.slot_id)
        return resume_checkpoint_or_refusal(launch, row.slot_id, slug, launch_copy, recorded_checkpoint)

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
            str(self._target.worktree),
        ]

    def _launch_copy_path(self, slug: str) -> Path:
        return self._launch_intents_dir / f"{slug}.json"

    def _write_launch_copy(self, launched_intent: dict[str, Any]) -> Path:
        launch_copy = self._launch_copy_path(launched_intent["slug"])
        self._launch_intents_dir.mkdir(parents=True, exist_ok=True)
        launch_copy.write_text(json.dumps(launched_intent, indent=2), encoding="utf-8")
        return launch_copy
