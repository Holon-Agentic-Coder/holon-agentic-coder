from __future__ import annotations

from enum import StrEnum

from sandbox_executor.provider_limits import LimitScope, limit_scope


class QuotaScope(StrEnum):
    PROVIDER = "provider"
    MODEL = "model"


def classify_quota_scope(output: str) -> QuotaScope:
    # why: a quota answer that names no scope is filed provider-wide, as an account limit is.
    return QuotaScope.MODEL if limit_scope(output) is LimitScope.MODEL else QuotaScope.PROVIDER


def is_account_wide_quota(output: str) -> bool:
    return limit_scope(output) is LimitScope.ACCOUNT
