from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.calibrate_retry import CalibrateFailure
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.preflight_quota_scope import is_account_wide_quota
from sandbox_executor.quota_park import ExhaustedRunner, QuotaStop
from sandbox_executor.quota_step_down import PAYLOAD_KEY, step_down_for_quota
from sandbox_executor.review_failure import parse_reset_time

_STEP_DOWNS_KEY = PAYLOAD_KEY


def _step_down_calibration_model(context: FlowContext, failure: CalibrateFailure) -> str | None:
    if not context.model:
        return None
    now = datetime.now(UTC)
    stop = QuotaStop(reset_at=parse_reset_time(failure.cause, now), account_wide=is_account_wide_quota(failure.cause))
    record = step_down_for_quota(context, ExhaustedRunner(context.agent, context.model), stop, now=now)
    if record is None:
        return None
    vars(context).setdefault(_STEP_DOWNS_KEY, []).append(record)
    return record["replacement_model"]


def _step_down_payload(context: FlowContext) -> dict[str, Any]:
    records = vars(context).get(_STEP_DOWNS_KEY)
    return {_STEP_DOWNS_KEY: list(records)} if records else {}
