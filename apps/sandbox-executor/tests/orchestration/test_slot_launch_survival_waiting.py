from __future__ import annotations

import pytest
from sandbox_executor.orchestration.slot_launch_survival import launch_survived


@pytest.mark.parametrize(
    ("exit_code", "status", "survived"),
    [(4, "awaiting_independent_check", True), (1, "not_ready", False), (4, "not_ready", False)],
)
def test_a_flow_that_finished_waiting_for_the_independent_check_counts_as_launched(
    exit_code: int, status: str, survived: bool
) -> None:
    assert launch_survived(exit_code, {"status": status}, freshly_written=True) is survived
