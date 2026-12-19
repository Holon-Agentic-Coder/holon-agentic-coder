from __future__ import annotations

from sandbox_executor.budgets import BudgetBreach
from sandbox_executor.plan_attempt import write_failure_detail


def record_stall_detail(repo_dir: str, breach: BudgetBreach, reason: str) -> None:
    if breach.budget_name == "stall":
        write_failure_detail(repo_dir, f"{breach.describe()}; {reason}")
