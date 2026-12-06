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
_EXPLICIT_MODEL_LIMIT_RE = re.compile(
    r"for\s+this\s+model"
    r"|\bmodel(?:'s)?\s+(?:spend|spending|rate|usage|token)\s+limit"
    r"|per-model\s+limit",
    re.IGNORECASE,
)
_SWITCH_MODEL_HINT_RE = re.compile(r"switch\s+to\s+(?:another|a\s+different)\s+model", re.IGNORECASE)
_EXPLICIT_ACCOUNT_QUOTA_RE = re.compile(
    r"credit\s+balance\s+is\s+too\s+low|individual\s+quota\s+reached",
    re.IGNORECASE,
)


def classify_quota_scope(output: str) -> QuotaScope:
    text = output or ""
    # why: explicit per-model wording names the exhausted scope even when the sentence also mentions the account.
    if _EXPLICIT_MODEL_LIMIT_RE.search(text):
        return QuotaScope.MODEL
    # why: an org or account limit outranks a "switch model" hint because no other model on the provider can succeed.
    if _ACCOUNT_WIDE_LIMIT_RE.search(text):
        return QuotaScope.PROVIDER
    if _SWITCH_MODEL_HINT_RE.search(text):
        return QuotaScope.MODEL
    return QuotaScope.PROVIDER


def is_account_wide_quota(output: str) -> bool:
    text = output or ""
    if _EXPLICIT_MODEL_LIMIT_RE.search(text):
        return False
    return bool(_ACCOUNT_WIDE_LIMIT_RE.search(text) or _EXPLICIT_ACCOUNT_QUOTA_RE.search(text))
