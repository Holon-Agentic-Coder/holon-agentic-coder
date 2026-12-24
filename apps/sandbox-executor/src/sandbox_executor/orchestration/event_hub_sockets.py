from __future__ import annotations

from sandbox_executor.env_resolve import env_value

DEFAULT_READ_SOCKET = "~/.holon/event-hub.sock"
DEFAULT_CTL_SOCKET = "~/.holon/event-hub-ctl.sock"
ENV_EVENT_HUB_SOCKET = "HOLON_EVENT_HUB_SOCKET"
CONTAINER_SOCKET_DIR = "/run/holon"
CONTAINER_READ_SOCKET = "/run/holon/event-hub.sock"


def default_read_socket() -> str:
    configured = (env_value(ENV_EVENT_HUB_SOCKET) or "").strip()
    return configured or DEFAULT_READ_SOCKET
