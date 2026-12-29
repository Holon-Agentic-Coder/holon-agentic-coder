from __future__ import annotations

from collections.abc import Sequence

from sandbox_executor.flow.review.acceptance_verdict import OPEN_FOR_PERSON_REASON


def _code_can_meet(unmet: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(criterion, reason) for criterion, reason in unmet if not reason.startswith(OPEN_FOR_PERSON_REASON)]


def _unmet_words(unmet: Sequence[tuple[str, str]], handover: str = "") -> str:
    for_code = _code_can_meet(unmet)
    for_a_person = [entry for entry in unmet if entry not in for_code]
    groups = [
        (for_code, "acceptance criteria unmet", handover),
        (for_a_person, "left open for a person", ""),
    ]
    return ". ".join(
        f"{len(entries)} {state}: {'; '.join(f'{criterion} ({reason})' for criterion, reason in entries)}{ending}"
        for entries, state, ending in groups
        if entries
    )
