from __future__ import annotations

import os

from sandbox_executor.flow.context import FlowContext


def kept_dry_run_checkpoint(context: FlowContext, checkpoint_path: str | None) -> str | None:
    # why: a dry run must not move the stage, orphan the branch pointer or copy new intent fields into the checkpoint
    if context.dry_run and checkpoint_path is not None and os.path.isfile(checkpoint_path):
        return checkpoint_path
    return None
