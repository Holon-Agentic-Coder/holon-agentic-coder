from __future__ import annotations

from typing import Protocol

from sandbox_executor.budgets import Budgets
from sandbox_executor.flow.context import FlowStage, StageResult


class _StageBudgetHost(Protocol):
    budgets: Budgets


class _StageBudgetMixin:
    def stage_budget_seconds(
        self: _StageBudgetHost, stage: FlowStage, result: StageResult | None = None
    ) -> float | None:
        if stage == FlowStage.REVIEW:
            iterations = 1
            if result is not None:
                consensus = result.payload.get("consensus") if isinstance(result.payload, dict) else None
                if isinstance(consensus, dict):
                    try:
                        # why: a resumed engine labels its single pass N, so passes run count, not the last label;
                        # why: a present "passes" wins even at 0 (a dispatchless run).
                        raw = consensus["passes"] if "passes" in consensus else consensus.get("iterations", 1)
                        iterations = max(1, int(raw))
                    except (TypeError, ValueError):
                        iterations = 1
            # why: same source as run_review_loop's per-iteration timer, so HOLON_STAGE_BUDGET_SECONDS applies to both.
            per_iteration = self.budgets.stage_seconds("review_iteration")
            return None if per_iteration is None else per_iteration * iterations
        return self.budgets.stage_seconds(stage.value)
