from __future__ import annotations

from sandbox_executor.agent_runner import SANDBOX_WORKSPACE_MOUNT
from sandbox_executor.env_resolve import env_value


def workspace_mounted(mount: str = SANDBOX_WORKSPACE_MOUNT) -> bool:
    return env_value("HOLON_TARGET_WORKTREE") == mount
