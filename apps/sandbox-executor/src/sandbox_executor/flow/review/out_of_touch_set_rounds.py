from __future__ import annotations

_MAX_WIDENINGS_PER_ITERATION = 5


def _widening_limit_refusal(widenings_made: int) -> str | None:
    if widenings_made < _MAX_WIDENINGS_PER_ITERATION:
        return None
    return (
        f"the touch set was widened {widenings_made} times in this iteration, which reaches the limit of "
        f"{_MAX_WIDENINGS_PER_ITERATION} widenings per review iteration"
    )
