from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from sandbox_executor.orchestration.card_moves import COLUMN_IN_REVIEW
from sandbox_executor.orchestration.slot_drafting import DRAFTING_PICK_CLASS
from sandbox_executor.orchestration.slot_model_jobs import (
    JOB_DIAGNOSE_HALT,
    JOB_DRAFT_INTENT,
    JOB_VERIFY_ACCEPTANCE,
    JobResult,
    ModelJobDispatcher,
)
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

STAGE_PICK = "pick"
STAGE_DRAFT = "draft"
STAGE_READINESS = "readiness"
STAGE_LAUNCH = "launch"
STAGE_VERIFY = "verify"
STAGE_POST_MERGE = "post_merge"
STAGE_ORDER = (STAGE_PICK, STAGE_DRAFT, STAGE_READINESS, STAGE_LAUNCH, STAGE_VERIFY, STAGE_POST_MERGE)
STAGE_DIAGNOSE = "diagnose"

OUTCOME_ADVANCED = "advanced"
OUTCOME_SKIPPED = "skipped"
OUTCOME_WAITING = "waiting"
OUTCOME_IDLE = "idle"
OUTCOME_STOPPED = "stopped"
OUTCOME_COMPLETE = "complete"
_RUN_HALTS = frozenset({OUTCOME_WAITING, OUTCOME_IDLE, OUTCOME_STOPPED, OUTCOME_COMPLETE})

REASON_LAUNCH_REFUSED = "launch refused"
REASON_POST_MERGE_FAILED = "post-merge failed"
READY_TO_MERGE_HEADING = "Ready to merge"
_READY_TO_MERGE_LINE_RE = re.compile(
    rf"^[ \t]*(?:#{{1,6}}[ \t]+)?(?P<em_start>\*\*|__|\*|_)?{re.escape(READY_TO_MERGE_HEADING)}:?(?(em_start)(?P=em_start):?)[ \t]*$"
)
REASON_PR_IS_DRAFT = "pull request is still a draft"
REASON_MISSING_READY_COMMENT = f"pull request lacks a {READY_TO_MERGE_HEADING} comment naming the current head SHA"
REASON_CARD_NOT_IN_REVIEW = f"Project #2 card is not in {COLUMN_IN_REVIEW}"
REASON_PROMOTION_STATE_MISSING = "pull request promotion state is unavailable"


@dataclass(frozen=True)
class PromotionState:
    is_draft: bool
    head_sha: str
    comments: tuple[str, ...] = ()
    card_column: str = ""


def has_ready_to_merge_comment(comments: Sequence[str], head_sha: str) -> bool:
    if not head_sha:
        return False
    return any(
        head_sha in body and any(_READY_TO_MERGE_LINE_RE.match(line) for line in body.splitlines())
        for body in comments
    )


def post_merge_gate_refusal(state: PromotionState) -> str | None:
    if state.is_draft:
        return REASON_PR_IS_DRAFT
    if not has_ready_to_merge_comment(state.comments, state.head_sha):
        return REASON_MISSING_READY_COMMENT
    if state.card_column != COLUMN_IN_REVIEW:
        return f"{REASON_CARD_NOT_IN_REVIEW} (current: {state.card_column or 'unknown'})"
    return None


@dataclass(frozen=True)
class LifecycleState:
    entry: WorkEntry | None = None
    completed: tuple[str, ...] = ()
    stopped_reason: str | None = None


@dataclass(frozen=True)
class StageRecord:
    slot_id: str
    card_id: str
    stage: str
    agent: str
    model: str
    outcome: str
    detail: str = ""


class LifecycleActions(Protocol):
    def pick(self, row: SlotRow) -> WorkEntry | None: ...

    def intent_files(self, entry: WorkEntry, /) -> tuple[str, ...]: ...

    def readiness_refusal(self, entry: WorkEntry) -> str | None: ...

    def launch(self, row: SlotRow, entry: WorkEntry) -> bool: ...

    def flow_finished(self, entry: WorkEntry) -> bool: ...

    def promotion_state(self, entry: WorkEntry) -> PromotionState | None: ...

    def post_merge(self, row: SlotRow, entry: WorkEntry) -> bool: ...


StageOutcome = tuple[LifecycleState, StageRecord]


def _entry(state: LifecycleState) -> WorkEntry:
    if state.entry is None:
        raise ValueError("lifecycle state has no picked entry")
    return state.entry


def _record(row: SlotRow, state: LifecycleState, stage: str, outcome: str, detail: str = "") -> StageRecord:
    card_id = state.entry.entry_id if state.entry is not None else ""
    return StageRecord(row.slot_id, card_id, stage, row.agent, row.model, outcome, detail)


def _advance(row: SlotRow, state: LifecycleState, stage: str, outcome: str = OUTCOME_ADVANCED) -> StageOutcome:
    return replace(state, completed=(*state.completed, stage)), _record(row, state, stage, outcome)


def _stop(row: SlotRow, state: LifecycleState, stage: str, reason: str) -> StageOutcome:
    return replace(state, stopped_reason=reason), _record(row, state, stage, OUTCOME_STOPPED, reason)


def _job_record(row: SlotRow, card_id: str, stage: str, result: JobResult) -> StageRecord:
    state = LifecycleState(entry=WorkEntry(entry_id=card_id, pick_class=""))
    if not result.ok:
        return _record(row, state, stage, OUTCOME_STOPPED, result.detail)
    return _record(row, state, stage, OUTCOME_ADVANCED)


def _normalise_path(raw: str, base: Path) -> Path:
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate.resolve(strict=False)
    return (base / candidate).resolve(strict=False)


def _paths_outside(
    written_paths: tuple[str, ...], allowed: tuple[str, ...], root: Path | str | None = None
) -> tuple[str, ...]:
    base = Path.cwd() if root is None else Path(root)
    allowed_resolved = {_normalise_path(path, base) for path in allowed}
    return tuple(path for path in written_paths if _normalise_path(path, base) not in allowed_resolved)


class SlotLifecycle:
    def __init__(self, actions: LifecycleActions, jobs: ModelJobDispatcher, *, root: Path | str | None = None) -> None:
        self.actions = actions
        self.jobs = jobs
        self._root = root
        self._stages: dict[str, Callable[[SlotRow, LifecycleState], StageOutcome]] = {
            STAGE_PICK: self._pick,
            STAGE_DRAFT: self._draft,
            STAGE_READINESS: self._readiness,
            STAGE_LAUNCH: self._launch,
            STAGE_VERIFY: self._verify,
            STAGE_POST_MERGE: self._post_merge,
        }

    def step(self, row: SlotRow, state: LifecycleState) -> StageOutcome:
        if state.stopped_reason is not None:
            return state, _record(row, state, "", OUTCOME_STOPPED, state.stopped_reason)
        if state.completed == STAGE_ORDER:
            return state, _record(row, state, "", OUTCOME_COMPLETE)
        next_stage = next(stage for stage in STAGE_ORDER if stage not in state.completed)
        return self._stages[next_stage](row, state)

    def run(self, row: SlotRow, state: LifecycleState | None = None) -> tuple[LifecycleState, tuple[StageRecord, ...]]:
        current = state or LifecycleState()
        records: list[StageRecord] = []
        while True:
            current, record = self.step(row, current)
            records.append(record)
            if record.outcome in _RUN_HALTS:
                return current, tuple(records)

    def diagnose(self, row: SlotRow, card_id: str, halt_text: str) -> StageRecord:
        result = self.jobs.dispatch(row, JOB_DIAGNOSE_HALT, card_id, {"halt_text": halt_text})
        return _job_record(row, card_id, STAGE_DIAGNOSE, result)

    def draft_entry(self, row: SlotRow, entry: WorkEntry) -> StageRecord:
        _, record = self._draft(row, LifecycleState(entry=entry, completed=(STAGE_PICK,)))
        return record

    def verify_acceptance(self, row: SlotRow, card_id: str, *, pr_number: int | str | None = None) -> StageRecord:
        payload: dict[str, object] = {"card_id": card_id}
        if pr_number is not None:
            payload["pr_number"] = pr_number
        result = self.jobs.dispatch(row, JOB_VERIFY_ACCEPTANCE, card_id, payload)
        return _job_record(row, card_id, STAGE_VERIFY, result)

    def _promotion_refusal(self, entry: WorkEntry) -> str | None:
        reader = getattr(self.actions, "promotion_state", None)
        if reader is None:
            return REASON_PROMOTION_STATE_MISSING
        promotion = reader(entry)
        if promotion is None:
            return REASON_PROMOTION_STATE_MISSING
        return post_merge_gate_refusal(promotion)

    def _pick(self, row: SlotRow, state: LifecycleState) -> StageOutcome:
        entry = self.actions.pick(row)
        if entry is None:
            return state, _record(row, state, STAGE_PICK, OUTCOME_IDLE)
        return _advance(row, replace(state, entry=entry), STAGE_PICK)

    def _draft(self, row: SlotRow, state: LifecycleState) -> StageOutcome:
        entry = _entry(state)
        if entry.pick_class != DRAFTING_PICK_CLASS:
            return _advance(row, state, STAGE_DRAFT, OUTCOME_SKIPPED)
        allowed = self.actions.intent_files(entry)
        payload = {"target_access": "read_only", "writable_paths": allowed}
        result = self.jobs.dispatch(row, JOB_DRAFT_INTENT, entry.entry_id, payload)
        if not result.ok:
            return _stop(row, state, STAGE_DRAFT, result.detail)
        stray = _paths_outside(result.written_paths, allowed, root=self._root)
        if stray:
            return _stop(row, state, STAGE_DRAFT, "draft wrote outside intent files: " + ", ".join(stray))
        return _advance(row, state, STAGE_DRAFT)

    def _readiness(self, row: SlotRow, state: LifecycleState) -> StageOutcome:
        refusal = self.actions.readiness_refusal(_entry(state))
        if refusal is not None:
            return _stop(row, state, STAGE_READINESS, refusal)
        return _advance(row, state, STAGE_READINESS)

    def _launch(self, row: SlotRow, state: LifecycleState) -> StageOutcome:
        if not self.actions.launch(row, _entry(state)):
            return _stop(row, state, STAGE_LAUNCH, REASON_LAUNCH_REFUSED)
        return _advance(row, state, STAGE_LAUNCH)

    def _verify(self, row: SlotRow, state: LifecycleState) -> StageOutcome:
        entry = _entry(state)
        if not self.actions.flow_finished(entry):
            return state, _record(row, state, STAGE_VERIFY, OUTCOME_WAITING)
        record = self.verify_acceptance(row, entry.entry_id)
        if record.outcome == OUTCOME_STOPPED:
            return replace(state, stopped_reason=record.detail), record
        refusal = self._promotion_refusal(entry)
        if refusal is not None:
            return _stop(row, state, STAGE_VERIFY, refusal)
        return replace(state, completed=(*state.completed, STAGE_VERIFY)), record

    def _post_merge(self, row: SlotRow, state: LifecycleState) -> StageOutcome:
        entry = _entry(state)
        refusal = self._promotion_refusal(entry)
        if refusal is not None:
            return _stop(row, state, STAGE_POST_MERGE, refusal)
        if not self.actions.post_merge(row, entry):
            return _stop(row, state, STAGE_POST_MERGE, REASON_POST_MERGE_FAILED)
        return _advance(row, state, STAGE_POST_MERGE, OUTCOME_COMPLETE)
