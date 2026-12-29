from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.module_budget_guard import budget_config_changes
from sandbox_executor.touch_set import TouchSet, entry_matches

NO_ROOT_SCOPE = "the child intent carries no root scope"
EXECUTION_NOT_PASSING = "the execution did not pass its tests"
BUDGET_CONFIG_CHANGE = "the touched files change a budget configuration"
FILES_OUTSIDE_ROOT_SCOPE = "the touched files lie outside the root scope"


@dataclass(frozen=True)
class RootScopeAdmission:
    admitted: bool
    refusal: str | None


def root_scope_touch_set(root_scope: Any) -> TouchSet | None:
    parsed = TouchSet.from_row(root_scope) if isinstance(root_scope, list) else None
    if parsed is None or not parsed.entries:
        return None
    return parsed


def outside_root_scope_files(declared: TouchSet, files: Sequence[str]) -> list[str]:
    return [path for path in files if not any(entry_matches(entry, path) for entry in declared.entries)]


def decide_root_scope_admission(root_scope: Any, files: Sequence[str], passing: bool) -> RootScopeAdmission:
    if not passing:
        return RootScopeAdmission(False, EXECUTION_NOT_PASSING)
    declared = root_scope_touch_set(root_scope)
    if declared is None:
        return RootScopeAdmission(False, NO_ROOT_SCOPE)
    if budget_config_changes(list(files)):
        return RootScopeAdmission(False, BUDGET_CONFIG_CHANGE)
    if outside_root_scope_files(declared, files):
        return RootScopeAdmission(False, FILES_OUTSIDE_ROOT_SCOPE)
    return RootScopeAdmission(True, None)
