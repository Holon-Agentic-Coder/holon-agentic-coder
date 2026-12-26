from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.cli.commands._flow_terminal_independent_check import (
    unmet_acceptance_exit_code,
    unmet_acceptance_status,
)


@pytest.mark.parametrize(
    ("acceptance", "exit_code", "status"),
    [
        ({"error": "acceptance_unverified", "unmet_boxes": []}, 4, "awaiting_independent_check"),
        ({"error": "acceptance_unverified", "unmet_boxes": ["Add `src/missing.py`"]}, 1, "not_ready"),
        ({"error": "acceptance_criteria_not_parsed", "unmet_boxes": []}, 4, "awaiting_independent_check"),
        ({"error": "acceptance_record_failed", "unmet_boxes": []}, 1, "not_ready"),
        ({"error": "acceptance_criteria_not_parsed", "unmet_boxes": [], "write_failed": True}, 1, "not_ready"),
        ({"unmet_boxes": ["Add `src/missing.py`"]}, 1, "not_ready"),
    ],
    ids=["unchecked", "unmet-and-unchecked", "not-parsed", "record-failed", "failed-clearing", "unmet"],
)
def test_only_an_unchecked_criterion_waits_and_a_real_failure_wins(
    acceptance: dict[str, Any], exit_code: int, status: str
) -> None:
    assert (unmet_acceptance_exit_code(acceptance), unmet_acceptance_status(acceptance)) == (exit_code, status)
