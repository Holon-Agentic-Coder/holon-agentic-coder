from __future__ import annotations

import re
from enum import StrEnum


class QuotaScope(StrEnum):
    PROVIDER = "provider"
    MODEL = "model"


_ACCOUNT_WIDE_LIMIT_RE = re.compile(
    r"(?:\borg\b|\borg's|organi[sz]ation|\baccount\b|\bworkspace\b|\bbilling\b)[^\n]{0,40}?"
    r"(?:limit|quota|spend|spending|budget)",
    re.IGNORECASE,
)
_MODEL_SCOPED_LIMIT_RE = re.compile(
    r"switch\s+to\s+(?:another|a\s+different)\s+model"
    r"|for\s+this\s+model"
    r"|\bmodel(?:'s)?\s+(?:spend|spending|rate|usage|token)\s+limit"
    r"|per-model\s+limit",
    re.IGNORECASE,
)


def classify_quota_scope(output: str) -> QuotaScope:
    text = output or ""
    # why: an org or account limit outranks a "switch model" hint because no other model on the provider can succeed.
    if _ACCOUNT_WIDE_LIMIT_RE.search(text):
        return QuotaScope.PROVIDER
    if _MODEL_SCOPED_LIMIT_RE.search(text):
        return QuotaScope.MODEL
    return QuotaScope.PROVIDER
