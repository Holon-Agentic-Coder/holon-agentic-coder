from __future__ import annotations

import re

MODEL_ERROR_RE = re.compile(
    r"invalid[\s_-]+model|unknown[\s_-]+model|unsupported[\s_-]+model|no\s+such\s+model"
    r"|model[\s_-]+not[\s_-]+found|model\b[^\n]{0,80}\b(?:not\s+found|does\s+not\s+exist)",
    re.IGNORECASE,
)


def is_model_error(text: str) -> bool:
    return MODEL_ERROR_RE.search(text) is not None


_AGY_MODEL_REJECTION_RE = re.compile(r"invalid model selection|is not recognized as a known model", re.IGNORECASE)


def is_agy_model_rejection(text: str) -> bool:
    return _AGY_MODEL_REJECTION_RE.search(text) is not None


UNKNOWN_MODEL_CAUSE = "unknown model"
_UNKNOWN_MODEL_SUMMARY_RE = re.compile(rf"code -?\d+ \({UNKNOWN_MODEL_CAUSE}\)")


def is_unknown_model_summary(text: object) -> bool:
    return isinstance(text, str) and _UNKNOWN_MODEL_SUMMARY_RE.search(text) is not None
