from __future__ import annotations

import os

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus


def kept_dry_run_checkpoint(context: FlowContext, checkpoint_path: str | None) -> str | None:
    # why: a dry run resume must not move the stage, point at a branch that does not exist or copy new intent
    # fields into the checkpoint a later amended resume reads, so it keeps the existing file untouched
    if context.dry_run and checkpoint_path is not None and os.path.isfile(checkpoint_path):
        return checkpoint_path
    return None


def skipped_by_flag(stage: FlowStage) -> StageResult:
    return StageResult(stage=stage, status=StageStatus.SKIPPED, payload={"skipped_by_flag": True})