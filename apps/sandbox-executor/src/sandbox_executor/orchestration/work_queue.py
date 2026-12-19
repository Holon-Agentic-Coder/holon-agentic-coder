from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

PICK_ORDER = ("unmet_acceptance", "resumable_halted", "launch_ready", "earlier_attempt", "untouched", "drafting")

RESUMABLE_FLOW_STATUSES = frozenset({"halted", "not_ready"})


@dataclass(frozen=True)
class WorkEntry:
    entry_id: str
    pick_class: str
    files: tuple[str, ...] = ()
    attempt_count: int = 0
    card_age_seconds: float = 0.0
    solo_only: bool = False
    blocked_by: tuple[str, ...] = ()
    rebuild_in_progress: bool = False


@dataclass(frozen=True)
class SkippedEntry:
    entry_id: str
    reason: str


@dataclass(frozen=True)
class PickResult:
    entry: WorkEntry | None
    skipped: tuple[SkippedEntry, ...] = ()


@dataclass(frozen=True)
class EligibilityContext:
    running_files: frozenset[str] = field(default_factory=frozenset)
    running_flow_count: int = 0
    open_pr_files: frozenset[str] | None = None


def _pick_rank(entry: WorkEntry) -> int:
    return PICK_ORDER.index(entry.pick_class)


def order_entries(entries: Iterable[WorkEntry]) -> tuple[WorkEntry, ...]:
    return tuple(sorted(entries, key=lambda entry: (_pick_rank(entry), -entry.attempt_count, entry.entry_id)))


def _has_open_pr_overlap(entry: WorkEntry, context: EligibilityContext) -> bool:
    return bool(entry.files) and bool(context.open_pr_files) and bool(context.open_pr_files.intersection(entry.files))


_SKIP_CHECKS: tuple[tuple[str, Callable[[WorkEntry, EligibilityContext], bool]], ...] = (
    ("blocked_by", lambda entry, context: bool(entry.blocked_by)),
    ("rebuild_in_progress", lambda entry, context: entry.rebuild_in_progress),
    ("overlap_running_flow", lambda entry, context: bool(context.running_files.intersection(entry.files))),
    ("github_unavailable", lambda entry, context: bool(entry.files) and context.open_pr_files is None),
    ("overlap_open_pr", _has_open_pr_overlap),
    ("solo_only", lambda entry, context: entry.solo_only and bool(context.running_flow_count)),
)


def _skip_reason(entry: WorkEntry, context: EligibilityContext) -> str | None:
    for reason, check in _SKIP_CHECKS:
        if check(entry, context):
            return reason
    return None


def build_eligibility_context(
    *,
    running_flow_files: Iterable[str],
    running_flow_count: int,
    read_open_pr_files: Callable[[], frozenset[str] | None],
) -> EligibilityContext:
    return EligibilityContext(
        running_files=frozenset(running_flow_files),
        running_flow_count=running_flow_count,
        open_pr_files=read_open_pr_files(),
    )


def build_running_context(running: Mapping[str, WorkEntry], open_pr_files: frozenset[str] | None) -> EligibilityContext:
    # why: the running set grows as slots launch inside one pass, so each pick rebuilds the context from the live set
    return EligibilityContext(
        running_files=frozenset(f for entry in running.values() for f in entry.files),
        running_flow_count=len(running),
        open_pr_files=open_pr_files,
    )


def pick_ready(entries: Iterable[WorkEntry], context: EligibilityContext) -> PickResult:
    skipped: list[SkippedEntry] = []
    for entry in order_entries(entries):
        reason = _skip_reason(entry, context)
        if reason is None:
            return PickResult(entry=entry, skipped=tuple(skipped))
        skipped.append(SkippedEntry(entry_id=entry.entry_id, reason=reason))
    return PickResult(entry=None, skipped=tuple(skipped))


def _classify_card(card: dict[str, object]) -> str:
    if card.get("acceptance_unmet"):
        return "unmet_acceptance"
    attempts = card.get("attempt_count", 0)
    if isinstance(attempts, int) and attempts > 0:
        return "earlier_attempt"
    if card.get("launch_ready"):
        return "launch_ready"
    return "drafting" if card.get("needs_draft") else "untouched"


def build_work_entries(
    intent_cards: Iterable[dict[str, object]], finished_flows: Iterable[dict[str, object]]
) -> tuple[WorkEntry, ...]:
    entries = [_entry_from_card(card) for card in intent_cards]
    entries.extend(_entry_from_flow(flow) for flow in finished_flows)
    return tuple(entries)


def _int_field(card: dict[str, object], key: str) -> int:
    value = card.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _float_field(card: dict[str, object], key: str) -> float:
    value = card.get(key)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _entry_from_card(card: dict[str, object]) -> WorkEntry:
    files = card.get("files", [])
    blocked = card.get("blocked_by", [])
    return WorkEntry(
        entry_id=str(card["entry_id"]),
        pick_class=_classify_card(card),
        files=tuple(str(entry) for entry in files) if isinstance(files, list) else (),
        attempt_count=_int_field(card, "attempt_count"),
        card_age_seconds=_float_field(card, "card_age_seconds"),
        solo_only=bool(card.get("solo_only", False)),
        blocked_by=tuple(str(name) for name in blocked) if isinstance(blocked, list) else (),
        rebuild_in_progress=bool(card.get("rebuild_in_progress", False)),
    )


def _entry_from_flow(flow: dict[str, object]) -> WorkEntry:
    files = flow.get("files", [])
    return WorkEntry(
        entry_id=f"resume:{flow['entry_id']}",
        pick_class="resumable_halted",
        files=tuple(str(entry) for entry in files) if isinstance(files, list) else (),
    )


def resumable_flows(flow_states: Iterable[tuple[str, dict[str, object] | None]]) -> tuple[dict[str, object], ...]:
    finished = []
    for entry_id, state in flow_states:
        status = state.get("status") if isinstance(state, dict) else None
        if status in RESUMABLE_FLOW_STATUSES:
            finished.append({"entry_id": entry_id, "files": (state or {}).get("files", [])})
    return tuple(finished)
