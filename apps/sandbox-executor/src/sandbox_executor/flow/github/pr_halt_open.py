from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.acceptance_contract import EVALUATED_UNMET_KEY
from sandbox_executor.flow.review.open_for_person import _code_can_meet


def _unmet_hold(record: Mapping[str, Any], unmet: Sequence[tuple[str, str]]) -> tuple[str, str] | None:
    # why: a record without the evaluated list holds the raw words of the judge, which may not open a criterion
    holding = _code_can_meet(unmet) if EVALUATED_UNMET_KEY in record else unmet
    if not holding:
        return None
    left_open = len(unmet) - len(holding)
    beside = f", {left_open} open for a person" if left_open else ""
    return "acceptance-unmet", f"{len(holding)} acceptance criteria unmet{beside}"
