from __future__ import annotations

import sys
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_acceptance_failure import (
    ACCEPTANCE_UNVERIFIED,
)
from sandbox_executor.cli.commands._flow_terminal_gate import TerminalVerdict
from sandbox_executor.cli.commands._flow_terminal_record import ACCEPTANCE_CRITERIA_NOT_PARSED
from sandbox_executor.exit_codes import AWAITING_INDEPENDENT_CHECK_EXIT_CODE
from sandbox_executor.flow.review.acceptance_verdict import OPEN_FOR_PERSON_REASON
from sandbox_executor.orchestration.flow_exit import AWAITING_INDEPENDENT_CHECK_STATUS

_INDEPENDENT_CHECK_NEXT_ACTION = "run the independent acceptance check; do not merge before it has passed"


def report_unmet_acceptance(acceptance: dict[str, Any]) -> None:
    unmet_boxes = acceptance.get("unmet_boxes") or []
    if cause := acceptance.get("cause"):
        print(f"Acceptance criteria not checked: {cause}", file=sys.stderr)
        if not unmet_boxes:
            return
    print("Unmet acceptance criteria (follow-up slice required):", file=sys.stderr)
    for box in unmet_boxes:
        print(f"  - {box}", file=sys.stderr)


def verdict_status(verdict: TerminalVerdict) -> tuple[str, str]:
    if not verdict.ready:
        return "not_ready", f"clear the cause and rerun holon flow: {verdict.cause}"
    if verdict.awaits_independent_check:
        return AWAITING_INDEPENDENT_CHECK_STATUS, _INDEPENDENT_CHECK_NEXT_ACTION
    return "ready", _INDEPENDENT_CHECK_NEXT_ACTION


def has_unmet_criterion(acceptance: dict[str, Any]) -> bool:
    open_for_person = {
        box["text"]
        for box in acceptance.get("boxes") or []
        if str(box.get("reason", "")).startswith(OPEN_FOR_PERSON_REASON)
    }
    return any(text not in open_for_person for text in acceptance.get("unmet_boxes") or [])


def _only_unchecked(acceptance: dict[str, Any]) -> bool:
    if acceptance.get("write_failed"):
        return False
    error = acceptance.get("error")
    if error == ACCEPTANCE_CRITERIA_NOT_PARSED:
        return True
    return error == ACCEPTANCE_UNVERIFIED and not has_unmet_criterion(acceptance)


def unmet_acceptance_status(acceptance: dict[str, Any]) -> str:
    return AWAITING_INDEPENDENT_CHECK_STATUS if _only_unchecked(acceptance) else "not_ready"


def unmet_acceptance_exit_code(acceptance: dict[str, Any]) -> int:
    if not _only_unchecked(acceptance):
        return 1
    print(
        f"holon flow terminal gate: finished, waits for the independent check: {acceptance.get('cause')}",
        file=sys.stderr,
    )
    return AWAITING_INDEPENDENT_CHECK_EXIT_CODE
