from __future__ import annotations

from typing import Any

from sandbox_executor.flow_limits import FINISHED_FLOW_EXIT_CODES
from sandbox_executor.orchestration.flow_exit import FINISHED_FLOW_CLASSES, classify_flow_exit


def launch_survived(exit_code: int | None, flow_state: dict[str, Any] | None, freshly_written: bool) -> bool:
    # why: a flow still running after the grace window is alive; a state file from it is reconciled on the next pass
    if exit_code is None:
        return True
    # why: a state file written in the grace window is this launch's own, so a flow that finished counts as launched
    if not freshly_written or exit_code not in FINISHED_FLOW_EXIT_CODES:
        return False
    return classify_flow_exit(flow_state, exit_code).flow_class in FINISHED_FLOW_CLASSES
