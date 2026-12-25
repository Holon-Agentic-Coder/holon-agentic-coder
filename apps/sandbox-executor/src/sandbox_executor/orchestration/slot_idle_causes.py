from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

ENTRY_SKIPPED = "entry_skipped"
OVERLAP_RUNNING_FLOW = "overlap_running_flow"
OVERLAP_OPEN_PR = "overlap_open_pr"
GITHUB_UNAVAILABLE = "github_unavailable"
FLOW_CAP = "flow_cap"
QUOTA_REFUSED = "quota_refused"
BASE_CI_WAIT = "base_ci_wait"
READINESS_REFUSED = "readiness_refused"
LAUNCH_REFUSED = "launch_refused"
SLOT_CLOSED = "slot_closed"
AWAITING_NEXT_PASS = "awaiting_next_pass"
UNKNOWN_CAUSE = "unknown_cause"

IDLE_CAUSE_DESCRIPTIONS: dict[str, str] = {
    "queue_empty": "no card was ready for a launch",
    "all_cards_parked": "every card left was parked or backing off after a failed attempt",
    ENTRY_SKIPPED: "cards were left but none fitted the free slot, for a reason no other cause names",
    OVERLAP_RUNNING_FLOW: "the next card touches files of a running flow",
    OVERLAP_OPEN_PR: "the next card touches files of an open pull request",
    GITHUB_UNAVAILABLE: "the files of the open pull requests could not be read, so an overlap could not be ruled out",
    FLOW_CAP: "the launch was refused because the flow cap of the host was reached",
    "github_quota_exhausted": "the GitHub request quota was exhausted",
    "github_backoff": "the GitHub request quota was below its reserve",
    QUOTA_REFUSED: "the launch was refused because a provider reported an exhausted quota or a rate limit",
    BASE_CI_WAIT: "the launch was refused while CI of the base branch was not green",
    READINESS_REFUSED: "the readiness check refused the card for a reason no other cause names",
    LAUNCH_REFUSED: "the launch was refused for a reason no other cause names",
    SLOT_CLOSED: "the slot gate held the slot closed",
    AWAITING_NEXT_PASS: "the slot became free and waited for the next pass to fill it",
    "host_limit": "the host load or the free memory was outside the limits of the slot",
    "slot_leased": "the slot or the card was held by another launch",
    "no_drafter": "the next card needs a draft and no drafter is configured",
    "draft_failed": "the draft job of the next card failed",
    UNKNOWN_CAUSE: "the pass recorded a cause that is not on this list",
}
IDLE_CAUSES: tuple[str, ...] = tuple(IDLE_CAUSE_DESCRIPTIONS)

_REFINED_SKIP_REASONS = frozenset({OVERLAP_RUNNING_FLOW, OVERLAP_OPEN_PR, GITHUB_UNAVAILABLE})
# why: a gate line that ends in proceeding is no refusal, so the base CI marker also needs the refusing word
_REFUSAL_MARKERS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("flow cap reached:",), FLOW_CAP),
    (("the launch overlaps running flow",), OVERLAP_RUNNING_FLOW),
    (("base ci gate:", "; refusing"), BASE_CI_WAIT),
    (("gate base_ci blocked",), BASE_CI_WAIT),
    (("quota exhausted",), QUOTA_REFUSED),
    (("quota_exhausted",), QUOTA_REFUSED),
    (("out of quota",), QUOTA_REFUSED),
    (("rate limit",), QUOTA_REFUSED),
)


@dataclass(frozen=True)
class FreeSlotEvidence:
    closed: bool
    raw_cause: str | None
    skip_reasons: Sequence[str]
    refusal_text: str | None


def skip_cause(skip_reasons: Sequence[str]) -> str:
    first_reason = skip_reasons[0] if skip_reasons else ENTRY_SKIPPED
    return first_reason if first_reason in _REFINED_SKIP_REASONS else ENTRY_SKIPPED


def refusal_cause(refusal_text: str, coarse_cause: str) -> str:
    lowered = refusal_text.lower()
    matching = (cause for fragments, cause in _REFUSAL_MARKERS if all(fragment in lowered for fragment in fragments))
    return next(matching, coarse_cause)


def documented_cause(cause: str) -> str:
    return cause if cause in IDLE_CAUSE_DESCRIPTIONS else UNKNOWN_CAUSE


def free_slot_cause(evidence: FreeSlotEvidence) -> str:
    if evidence.closed:
        return SLOT_CLOSED
    if evidence.raw_cause == ENTRY_SKIPPED:
        return skip_cause(evidence.skip_reasons)
    if evidence.raw_cause == READINESS_REFUSED:
        return refusal_cause(evidence.refusal_text or "", READINESS_REFUSED)
    if evidence.raw_cause is not None:
        return documented_cause(evidence.raw_cause)
    if evidence.refusal_text is not None:
        return refusal_cause(evidence.refusal_text, LAUNCH_REFUSED)
    return AWAITING_NEXT_PASS
