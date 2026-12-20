from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, TypeVar

T = TypeVar("T")

VALID_WAIT_CONDITIONS: frozenset[str] = frozenset(
    {"ci-settled", "review-updated", "head-changed", "state-changed", "merge-conflict", "any"}
)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _copy_list(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [dict(item) for item in items]


@dataclass(frozen=True)
class EventInput:
    source: str
    event_type: str
    repo: str
    pr_number: int | None = None
    summary: Mapping[str, Any] = field(default_factory=dict)
    occurred_at: str | None = None


@dataclass(frozen=True)
class EventRecord:
    seq: int
    source: str
    event_type: str
    repo: str
    pr_number: int | None
    summary: dict[str, Any]
    occurred_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PrSnapshot:
    repo: str
    pr_number: int
    pr: dict[str, Any] = field(default_factory=dict)
    checks: list[dict[str, Any]] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OpenPrsSnapshot:
    repo: str
    prs: list[dict[str, Any]]
    files_by_pr: dict[int, list[dict[str, Any]]]
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "prs": _copy_list(self.prs),
            "files_by_pr": {str(num): _copy_list(files) for num, files in self.files_by_pr.items()},
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class BoardSnapshot:
    repo: str
    snapshot: dict[str, Any]
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {"repo": self.repo, "snapshot": dict(self.snapshot), "updated_at": self.updated_at}


@dataclass(frozen=True)
class WaitQuery:
    pr_number: int
    condition: str = "ci-settled"
    timeout: float = 600.0
    since_seq: int | None = None
    repo: str | None = None


def _checks_are_settled(checks: Sequence[Mapping[str, Any]]) -> bool:
    return bool(checks) and all(
        str(c.get("status", "")).lower() == "completed" or bool(c.get("conclusion")) for c in checks
    )


def _check_ci_settled(snapshot: PrSnapshot | None, events: Sequence[EventRecord]) -> bool:
    if snapshot is not None and _checks_are_settled(snapshot.checks):
        return True
    return any(
        "check_suite" in e.event_type.lower()
        and (bool(e.summary.get("conclusion")) or str(e.summary.get("status", "")).lower() == "completed")
        for e in events
    )


def _check_state_changed(snapshot: PrSnapshot | None, events: Sequence[EventRecord]) -> bool:
    if any("state" in e.event_type.lower() for e in events):
        return True
    if snapshot is None:
        return False
    pr = snapshot.pr
    return str(pr.get("state", "")).lower() == "closed" or bool(pr.get("merged") or pr.get("merged_at"))


def _check_merge_conflict(snapshot: PrSnapshot | None, events: Sequence[EventRecord]) -> bool:
    if any("merge_conflict" in e.event_type.lower() for e in events):
        return True
    if snapshot is None:
        return False
    return snapshot.pr.get("mergeable") is False or str(snapshot.pr.get("mergeable_state", "")).lower() == "dirty"


_CONDITION_CHECKERS: dict[str, Callable[[PrSnapshot | None, Sequence[EventRecord]], bool]] = {
    "ci-settled": _check_ci_settled,
    "review-updated": lambda _, events: any("review" in e.event_type.lower() for e in events),
    "head-changed": lambda _, events: any(
        "head" in e.event_type.lower() or e.event_type.lower() == "push" for e in events
    ),
    "state-changed": _check_state_changed,
    "merge-conflict": _check_merge_conflict,
    "any": lambda _, events: bool(events),
}


def matches_wait_condition(condition: str, snapshot: PrSnapshot | None, new_events: Sequence[EventRecord]) -> bool:
    checker = _CONDITION_CHECKERS.get(condition)
    if checker is None:
        raise ValueError(f"unsupported wait condition: {condition}")
    return checker(snapshot, new_events)


class EventHubStore:
    def __init__(self, max_events: int = 1000) -> None:
        if max_events < 1:
            raise ValueError("max_events must be >= 1")
        # why: RLock lets predicates passed to wait_for call store getters without deadlocking.
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._events: deque[EventRecord] = deque(maxlen=max_events)
        self._max_events, self._seq, self._closed = max_events, 0, False
        self._pr_snapshots: dict[tuple[str, int], PrSnapshot] = {}
        self._open_prs: dict[str, OpenPrsSnapshot] = {}
        self._boards: dict[str, BoardSnapshot] = {}

    def latest_seq(self) -> int:
        with self._lock:
            return self._seq

    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def mark_closed(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def append_event(self, event: EventInput) -> EventRecord:
        with self._condition:
            self._seq += 1
            record = EventRecord(
                seq=self._seq,
                source=event.source,
                event_type=event.event_type,
                repo=event.repo,
                pr_number=event.pr_number,
                summary=dict(event.summary),
                occurred_at=event.occurred_at or utc_now_iso(),
            )
            self._events.append(record)
            self._condition.notify_all()
            return record

    def events_since(
        self, since_seq: int = 0, repo: str | None = None, pr_number: int | None = None
    ) -> list[EventRecord]:
        with self._lock:
            return [
                r
                for r in self._events
                if r.seq > since_seq
                and (repo is None or r.repo == repo)
                and (pr_number is None or r.pr_number == pr_number)
            ]

    def update_pr_snapshot(self, snapshot: PrSnapshot) -> PrSnapshot:
        stored = PrSnapshot(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            pr=dict(snapshot.pr),
            checks=_copy_list(snapshot.checks),
            reviews=_copy_list(snapshot.reviews),
            files=_copy_list(snapshot.files),
            updated_at=snapshot.updated_at or utc_now_iso(),
        )
        with self._condition:
            self._pr_snapshots[(stored.repo, stored.pr_number)] = stored
            self._condition.notify_all()
            return stored

    def get_pr_snapshot(self, pr_number: int, repo: str | None = None) -> PrSnapshot | None:
        with self._lock:
            if repo is not None:
                return self._pr_snapshots.get((repo, pr_number))
            return next((s for (_, num), s in self._pr_snapshots.items() if num == pr_number), None)

    def remove_pr_snapshot(self, repo: str, pr_number: int) -> bool:
        with self._condition:
            removed = self._pr_snapshots.pop((repo, pr_number), None) is not None
            if removed:
                self._condition.notify_all()
            return removed

    def update_open_prs(
        self,
        repo: str,
        prs: Sequence[Mapping[str, Any]],
        files_by_pr: Mapping[int, Sequence[Mapping[str, Any]]] | None = None,
    ) -> OpenPrsSnapshot:
        with self._condition:
            existing = self._open_prs.get(repo)
            merged_files = dict(existing.files_by_pr) if existing is not None else {}
            if files_by_pr is not None:
                merged_files = {int(num): _copy_list(items) for num, items in files_by_pr.items()}
            stored = OpenPrsSnapshot(repo=repo, prs=_copy_list(prs), files_by_pr=merged_files, updated_at=utc_now_iso())
            self._open_prs[repo] = stored
            self._condition.notify_all()
            return stored

    def update_pr_files(self, repo: str, pr_number: int, files: Sequence[Mapping[str, Any]]) -> None:
        copied = _copy_list(files)
        with self._condition:
            existing_pr = self._pr_snapshots.get((repo, pr_number))
            if existing_pr is not None:
                self._pr_snapshots[(repo, pr_number)] = replace(existing_pr, files=copied, updated_at=utc_now_iso())
            existing_open = self._open_prs.get(repo)
            if existing_open is not None:
                updated_map = {**existing_open.files_by_pr, pr_number: copied}
                self._open_prs[repo] = replace(existing_open, files_by_pr=updated_map, updated_at=utc_now_iso())
            self._condition.notify_all()

    def get_open_prs(self, repo: str | None = None) -> OpenPrsSnapshot | None:
        with self._lock:
            if repo is not None:
                return self._open_prs.get(repo)
            return next(iter(self._open_prs.values())) if len(self._open_prs) == 1 else None

    def update_board_snapshot(self, repo: str, snapshot: Mapping[str, Any]) -> BoardSnapshot:
        stored = BoardSnapshot(repo=repo, snapshot=dict(snapshot), updated_at=utc_now_iso())
        with self._condition:
            self._boards[repo] = stored
            self._condition.notify_all()
            return stored

    def get_board_snapshot(self, repo: str | None = None) -> BoardSnapshot | None:
        with self._lock:
            if repo is not None:
                return self._boards.get(repo)
            return next(iter(self._boards.values())) if len(self._boards) == 1 else None

    def wait_for(self, predicate: Callable[[], T | None], timeout: float) -> T | None:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._condition:
            while True:
                result = predicate()
                if result:
                    return result
                if self._closed:
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(timeout=remaining)

    def _wait_payload(self, query: WaitQuery, baseline: int, matched: bool) -> dict[str, Any]:
        snapshot = self.get_pr_snapshot(query.pr_number, repo=query.repo)
        events = self.events_since(baseline, repo=query.repo, pr_number=query.pr_number)
        return {
            "matched": matched,
            "condition": query.condition,
            "snapshot": snapshot.to_dict() if snapshot is not None else None,
            "events": [event.to_dict() for event in events],
            "last_seq": self.latest_seq(),
        }

    def wait_for_condition(self, query: WaitQuery) -> dict[str, Any]:
        if query.condition not in VALID_WAIT_CONDITIONS:
            raise ValueError(f"unsupported wait condition: {query.condition}")
        baseline = query.since_seq if query.since_seq is not None else self.latest_seq()

        def _evaluate() -> dict[str, Any] | None:
            snapshot = self.get_pr_snapshot(query.pr_number, repo=query.repo)
            events = self.events_since(baseline, repo=query.repo, pr_number=query.pr_number)
            if matches_wait_condition(query.condition, snapshot, events):
                return self._wait_payload(query, baseline, matched=True)
            return None

        result = self.wait_for(_evaluate, timeout=query.timeout)
        return result if result is not None else self._wait_payload(query, baseline, matched=False)

    def health_summary(self, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            repos = sorted({repo for repo, _ in self._pr_snapshots} | set(self._open_prs) | set(self._boards))
            summary: dict[str, Any] = {
                "ok": not self._closed,
                "closed": self._closed,
                "cached_prs": len(self._pr_snapshots),
                "repos": repos,
                "buffered_events": len(self._events),
                "max_events": self._max_events,
                "latest_seq": self._seq,
            }
        if extra:
            summary.update(extra)
        return summary
