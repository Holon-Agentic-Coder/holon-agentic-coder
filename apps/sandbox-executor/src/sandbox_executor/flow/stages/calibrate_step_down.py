from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.calibrate_retry import CalibrateFailure
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.quota_park import ExhaustedRunner, QuotaStop
from sandbox_executor.quota_step_down import PAYLOAD_KEY, step_down_for_quota

_STEP_DOWNS_KEY = PAYLOAD_KEY


def _step_down_calibration_model(context: FlowContext, failure: CalibrateFailure) -> str | None:
    if not context.model:
        return None
    # why: the failure was classified from the final error line; its whole cause may quote another limit sentence.
    stop = QuotaStop(reset_at=failure.reset_at, account_wide=failure.account_wide, unknown_zone=failure.unknown_zone)
    runner = ExhaustedRunner(context.agent, context.model)
    record = step_down_for_quota(context, runner, stop, now=datetime.now(UTC))
    if record is None:
        return None
    vars(context).setdefault(_STEP_DOWNS_KEY, []).append(record)
    return record["replacement_model"]


def _step_down_payload(context: FlowContext) -> dict[str, Any]:
    records = vars(context).get(_STEP_DOWNS_KEY)
    return {_STEP_DOWNS_KEY: list(records)} if records else {}
