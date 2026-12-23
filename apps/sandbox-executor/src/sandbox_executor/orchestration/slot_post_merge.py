from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from sandbox_executor.orchestration.card_moves import EVENT_POST_MERGE, CardMoveResult
from sandbox_executor.orchestration.event_hub_client import EventHubClient, EventHubClientError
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
_PR_REFERENCE = re.compile(
    r"(?P<plain>[1-9]\d*)|https://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(?P<url_num>[1-9]\d*)"
)


def _parse_pr_reference(pr_ref: str) -> tuple[int, str | None] | None:
    match = _PR_REFERENCE.fullmatch(pr_ref)
    if match is None:
        return None
    if match["plain"] is not None:
        return int(match["plain"]), None
    return int(match["url_num"]), match["repo"]


def _is_snapshot_merged(snapshot: Mapping[str, Any]) -> bool | None:
    raw_pr = snapshot.get("pr")
    pr_data = raw_pr if isinstance(raw_pr, Mapping) else snapshot
    if (
        str(pr_data.get("state") or "").upper() == MERGED_STATE
        or bool(pr_data.get("merged"))
        or bool(pr_data.get("merged_at"))
    ):
        return True
    if "state" in pr_data or "merged" in pr_data or "merged_at" in pr_data:
        return False
    return None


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


@dataclass
class PostMergeRunner:
    gh: GhRunner
    card_moves: CardMoveRecorder
    log: StageRecordLog
    now: Callable[[], float]
    state_dir: Path
    event_client: EventHubClient | None = None
    repo: str | None = None

    def __post_init__(self) -> None:
        self._gh = self.gh
        self._card_moves = self.card_moves
        self._log = self.log
        self._now = self.now
        self._awaiting_path = Path(self.state_dir) / AWAITING_FILE
        self._event_client = self.event_client
        self._repo = self.repo

    def after_verified(self, row: SlotRow, card_id: str, pr_ref: str) -> bool:
        awaited = AwaitedMerge(card_id, row.slot_id, row.agent, row.model, pr_ref)
        return self._referenced(awaited) and self._check(awaited)

    def await_merge(self, row: SlotRow, card_id: str, pr_ref: str) -> bool:
        awaited = AwaitedMerge(card_id, row.slot_id, row.agent, row.model, pr_ref)
        if not self._referenced(awaited):
            return False
        self._store({**self._awaiting(), card_id: awaited})
        merged = self._check(awaited)
        if merged:
            self._stop_awaiting(card_id)
        return merged

    def check_awaiting(self) -> tuple[str, ...]:
        settled: list[str] = []
        for awaited in self._awaiting().values():
            if self._check(awaited):
                self._stop_awaiting(awaited.card_id)
                settled.append(awaited.card_id)
        return tuple(settled)

    def _stop_awaiting(self, card_id: str) -> None:
        remaining = self._awaiting()
        remaining.pop(card_id, None)
        self._store(remaining)

    def _referenced(self, awaited: AwaitedMerge) -> bool:
        if awaited.pr_ref:
            return True
        self._log_outcome(awaited, OUTCOME_STOPPED, REASON_NO_PR_REFERENCE, self._now())
        return False

    def _check(self, awaited: AwaitedMerge) -> bool:
        now = self._now()
        if not self._merged(awaited.pr_ref):
            self._log_outcome(awaited, OUTCOME_STOPPED, REASON_NOT_MERGED, now)
            return False
        moved = self._card_moves.record(EVENT_POST_MERGE, awaited.card_id, awaited.slot_id, now)
        if moved is not None and not moved.moved:
            self._log_outcome(awaited, OUTCOME_STOPPED, moved.cause or REASON_MOVE_FAILED, now)
            return False
        self._log_outcome(awaited, OUTCOME_ADVANCED, "", now)
        return True

    def _merged(self, pr_ref: str) -> bool:
        parsed = _parse_pr_reference(pr_ref)
        if parsed is None:
            return False
        pr_number, url_repo = parsed
        if self._event_client is not None:
            try:
                snapshot = self._event_client.read_prs(pr_number, repo=url_repo or self._repo)
            except EventHubClientError:
                snapshot = None
            if isinstance(snapshot, Mapping):
                merged = _is_snapshot_merged(snapshot)
                if merged is not None:
                    return merged
        payload = gh_payload(self._gh, ["pr", "view", pr_ref, "--json", "state"])
        return isinstance(payload, dict) and payload.get("state") == MERGED_STATE

    def _log_outcome(self, awaited: AwaitedMerge, outcome: str, detail: str, now: float) -> None:
        record = StageRecord(
            awaited.slot_id, awaited.card_id, STAGE_POST_MERGE, awaited.agent, awaited.model, outcome, detail
        )
        self._log.append(record, now)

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
