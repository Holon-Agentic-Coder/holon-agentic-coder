from __future__ import annotations

import sandbox_executor.launcher.mounts as mount_args
from sandbox_executor.agent_runner import INTENT_CREATOR_ROLE


def role_session_mounts(role: str, agent_id: str) -> list[str]:
    event_hub_mounts = mount_args.event_hub_socket_mounts()
    # why: the intent-creator never invokes a runner, so its container needs no runner session mounts; on macOS
    # why: Docker Desktop the antigravity read-only session bind with nested tmpfs mountpoints exits 125.
    if role == INTENT_CREATOR_ROLE:
        return event_hub_mounts
    return [*mount_args.get_agent_session_mounts(agent_id), *event_hub_mounts]
