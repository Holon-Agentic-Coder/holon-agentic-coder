from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from sandbox_executor.orchestration.card_moves import EVENT_POST_MERGE, CardMoveResult
from sandbox_executor.orchestration.slot_card_feed import gh_payload
from sandbox_executor.orchestration.slot_lifecycle import (
    OUTCOME_ADVANCED,
    OUTCOME_STOPPED,
    STAGE_POST_MERGE,
    StageRecord,
)
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.superseded_pr_gh import GhRunner

AWAITING_FILE = "post-merge-awaiting.json"
REASON_NOT_MERGED = "pull request not merged"
REASON_NO_PR_REFERENCE = "no pull request reference"
REASON_MOVE_FAILED = "card move failed"
MERGED_STATE = "MERGED"
_PR_REFERENCE = re.compile(r"[1-9]\d*|https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9]\d*")


def pr_reference(flow_state: Mapping[str, Any]) -> str:
    for key in ("pr_number", "pr_url"):
        value = flow_state.get(key)
        if isinstance(value, int | str) and not isinstance(value, bool) and str(value).strip():
            return str(value).strip()
    return ""


class CardMoveRecorder(Protocol):
    def record(self, event: str, entry_id: str, slot_id: str, timestamp: float) -> CardMoveResult | None: ...


class StageRecordLog(Protocol):
    def append(self, record: StageRecord, timestamp: float) -> None: ...


@dataclass(frozen=True)
class AwaitedMerge:
    card_id: str
    slot_id: str
    agent: str
    model: str
    pr_ref: str


class PostMergeRunner:
    def __init__(
        self, gh: GhRunner, card_moves: CardMoveRecorder, log: StageRecordLog, now: Callable[[], float], state_dir: Path
    ) -> None:
        self._gh = gh
        self._card_moves = card_moves
        self._log = log
        self._now = now
        self._awaiting_path = Path(state_dir) / AWAITING_FILE

    def after_verified(self, row: SlotRow, card_id: str, pr_ref: str) -> bool:
        awaited = AwaitedMerge(card_id, row.slot_id, row.agent, row.model, pr_ref)
        return self._referenced(awaited) and self._check(awaited)

    def await_merge(self, row: SlotRow, card_id: str, pr_ref: str) -> bool:
        awaited = AwaitedMerge(card_id, row.slot_id, row.agent, row.model, pr_ref)
        if not self._referenced(awaited):
            return False
        self._store({**self._awaiting(), card_id: awaited})
        return self._settle(awaited)

    def check_awaiting(self) -> tuple[str, ...]:
        return tuple(awaited.card_id for awaited in self._awaiting().values() if self._settle(awaited))

    def _settle(self, awaited: AwaitedMerge) -> bool:
        if not self._check(awaited):
            return False
        remaining = self._awaiting()
        remaining.pop(awaited.card_id, None)
        self._store(remaining)
        return True

    def _referenced(self, awaited: AwaitedMerge) -> bool:
        if awaited.pr_ref:
            return True
        self._log.append(self._record(awaited, OUTCOME_STOPPED, REASON_NO_PR_REFERENCE), self._now())
        return False

    def _check(self, awaited: AwaitedMerge) -> bool:
        now = self._now()
        if not self._merged(awaited.pr_ref):
            self._log.append(self._record(awaited, OUTCOME_STOPPED, REASON_NOT_MERGED), now)
            return False
        moved = self._card_moves.record(EVENT_POST_MERGE, awaited.card_id, awaited.slot_id, now)
        if moved is not None and not moved.moved:
            self._log.append(self._record(awaited, OUTCOME_STOPPED, moved.cause or REASON_MOVE_FAILED), now)
            return False
        self._log.append(self._record(awaited, OUTCOME_ADVANCED), now)
        return True

    def _merged(self, pr_ref: str) -> bool:
        if not _PR_REFERENCE.fullmatch(pr_ref):
            return False
        payload = gh_payload(self._gh, ["pr", "view", pr_ref, "--json", "state"])
        return isinstance(payload, dict) and payload.get("state") == MERGED_STATE

    @staticmethod
    def _record(awaited: AwaitedMerge, outcome: str, detail: str = "") -> StageRecord:
        return StageRecord(
            awaited.slot_id, awaited.card_id, STAGE_POST_MERGE, awaited.agent, awaited.model, outcome, detail
        )

    def _awaiting(self) -> dict[str, AwaitedMerge]:
        try:
            raw = json.loads(self._awaiting_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            card_id: AwaitedMerge(**{key: str(fields.get(key, "")) for key in AwaitedMerge.__dataclass_fields__})
            for card_id, fields in raw.items()
            if isinstance(fields, dict)
        }

    def _store(self, awaiting: dict[str, AwaitedMerge]) -> None:
        self._awaiting_path.parent.mkdir(parents=True, exist_ok=True)
        staged = self._awaiting_path.with_suffix(".tmp")
        payload = {card_id: asdict(awaited) for card_id, awaited in awaiting.items()}
        staged.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        staged.replace(self._awaiting_path)
