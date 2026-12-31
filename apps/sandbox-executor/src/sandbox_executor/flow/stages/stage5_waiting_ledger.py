from __future__ import annotations

from sandbox_executor.flow.calibrate_sync import _MERGED_FOLLOW_UP_ATTR
from sandbox_executor.flow.context import FlowContext, StageResult
from sandbox_executor.flow.review.timing_gate_block import _TIMING_STOP_KEY


def _stopped_on_timing_gate(result: StageResult | None) -> bool:
    record = result.payload.get("merged_head_ci") if result is not None else None
    return isinstance(record, dict) and record.get(_TIMING_STOP_KEY) is True


def _waiting_ledger_goes_out(context: FlowContext, result: StageResult | None) -> bool:
    if getattr(context, _MERGED_FOLLOW_UP_ATTR, None) is not None:
        return False
    if not _stopped_on_timing_gate(result):
        return True
    # why: a push makes a new head, so CI would start again and the runs named in the stop would belong to an old head
    context.log("Stage 5 stopped on a red timing gate: ledger commits not pushed yet stay local until the next push.")
    return False
