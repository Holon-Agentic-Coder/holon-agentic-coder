from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.calibrate_retry import CalibrateFailure
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.provider_limits import named_limit
from sandbox_executor.quota_park import ExhaustedRunner, QuotaStop
from sandbox_executor.quota_step_down import PAYLOAD_KEY, step_down_for_quota

_STEP_DOWNS_KEY = PAYLOAD_KEY


def _step_down_calibration_model(context: FlowContext, failure: CalibrateFailure) -> str | None:
    if not context.model:
        return None
    now = datetime.now(UTC)
    if failure.reset_at is not None or failure.account_wide or failure.unknown_zone is not None:
        stop = QuotaStop(
            reset_at=failure.reset_at, account_wide=failure.account_wide, unknown_zone=failure.unknown_zone
        )
    else:
        named = named_limit(failure.cause, now)
        stop = QuotaStop(reset_at=named.reset_at, account_wide=named.account_wide, unknown_zone=named.unknown_zone)
    record = step_down_for_quota(context, ExhaustedRunner(context.agent, context.model), stop, now=now)
    if record is None:
        return None
    vars(context).setdefault(_STEP_DOWNS_KEY, []).append(record)
    return record["replacement_model"]


def _step_down_payload(context: FlowContext) -> dict[str, Any]:
    records = vars(context).get(_STEP_DOWNS_KEY)
    return {_STEP_DOWNS_KEY: list(records)} if records else {}
