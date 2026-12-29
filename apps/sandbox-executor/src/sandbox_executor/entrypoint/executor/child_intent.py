from __future__ import annotations

import os
import sys
from typing import Any

from sandbox_executor.entrypoint.execution_args import _INTENTS_LEDGER_RELPATH, _read_intent_row
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.plan_paths import bare_branch, is_child_plan_branch


def read_executed_intent(repo_dir: str, plan_branch: str, recorded_intent_branch: str) -> dict[str, Any] | None:
    plan = bare_branch(plan_branch)
    for row in reversed(read_merged_rows(os.path.join(repo_dir, _INTENTS_LEDGER_RELPATH))):
        if bare_branch(str(row.get("branch") or "")) == plan:
            return row
    if is_child_plan_branch(plan):
        print(
            f"Warning: no readable intents row for sub-intent branch '{plan_branch}'; using '{recorded_intent_branch}'",
            file=sys.stderr,
        )
    return _read_intent_row(repo_dir, recorded_intent_branch)
