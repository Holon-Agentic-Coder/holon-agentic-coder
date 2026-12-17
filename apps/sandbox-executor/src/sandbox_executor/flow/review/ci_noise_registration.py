from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sandbox_executor.flow.github.ci_policy import _is_failed, _is_passed, _is_pending, _is_skipped


def _matching_checks(ci_status: Mapping[str, Any], names: set[str]) -> list[dict[str, Any]]:
    checks = ci_status.get("checks") or []
    return [check for check in checks if isinstance(check, dict) and str(check.get("name") or "") in names]


def _rerun_registered(ci_status: Mapping[str, Any], names: set[str]) -> bool:
    if not names or ci_status.get("source") != "github_cli":
        return False
    matching = _matching_checks(ci_status, names)
    if any(_is_failed(check) or str(check.get("bucket") or "").lower() == "cancel" for check in matching):
        return False
    if any(_is_pending(check) for check in matching):
        return True
    passed = {str(check.get("name") or "") for check in matching if _is_passed(check) or _is_skipped(check)}
    return passed >= names
