import logging
import os
from pathlib import Path

from sandbox_executor.agent_id import normalise_agent_id
from sandbox_executor.github_token import (
    CommandRunner as CommandRunner,
)
from sandbox_executor.github_token import (
    _run_gh as _run_gh,
)
from sandbox_executor.github_token import (
    resolve_github_token as resolve_github_token,
)
from sandbox_executor.launcher.antigravity_mounts import antigravity_session_mounts as antigravity_session_mounts
from sandbox_executor.launcher.pi_mounts import get_pi_mounts as get_pi_mounts
from sandbox_executor.runners import RUNNER_SPECS

logger = logging.getLogger(__name__)

# why: --add-host only overrides name resolution inside the container; a direct request to 169.254.169.254 is not
# why: blocked, and a per-container network-level block needs a host firewall rule a plain docker run cannot set.
BLOCKED_METADATA_HOSTS: list[str] = [
    "169.254.169.254",
    "metadata.google.internal",
    "instance-data",
]
SINKHOLE_IP: str = "127.0.0.1"
ROLE_CONTAINER_UID = 1000
# why: launcher may not import orchestration (orchestration reaches launcher through flow, so the edge closes a package
# why: import cycle); the value equals orchestration.event_hub_sockets.CONTAINER_READ_SOCKET, pinned by a drift test.
CONTAINER_EVENT_HUB_SOCKET = "/run/holon/event-hub.sock"


# why: role containers omit --read-only because runtime writes and baked caches live directly under /home/holon/:
# why: (1) entrypoint/role_dispatcher.sh writes the merged CA bundle to /home/holon/.holon-ca-bundle.crt, a single
# why: file directly in /home/holon/ that Docker --tmpfs cannot mount; (2) role containers run git config --global,
# why: writing /home/holon/.gitconfig directly in /home/holon/; (3) agent_runner.py sets
# why: SANDBOX_UV_PROJECT_ENVIRONMENT=/home/holon/.cache/holon-venv, written at runtime under /home/holon/.cache;
# why: (4) Dockerfile pre-warms the offline prettier cache at /home/holon/.npm/_npx (read by calibration_format.py),
# why: which shadowing /home/holon/.npm with --tmpfs would wipe; (5) agent CLIs (claude, opencode, pi, codex) live
# why: under /home/holon/.local and write state/config directly under /home/holon/ without scoped tmpfs specs.
def build_network_isolation_args(
    token_reduce: bool = False,
    network_mode: str | None = None,
) -> list[str]:
    args = [
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
    ]

    for host in BLOCKED_METADATA_HOSTS:
        args.extend(["--add-host", f"{host}:{SINKHOLE_IP}"])

    if network_mode and not token_reduce:
        args.extend(["--network", network_mode])

    return args


def get_agent_session_mounts(agent_id: str) -> list[str]:
    spec = RUNNER_SPECS.get(normalise_agent_id(agent_id))
    return [] if spec is None else spec.build_session_mounts(os.path.expanduser("~"))


# why: --mount refuses a missing source where -v would create a host directory, and the hub socket stays owner-only,
# why: so the container user can connect only when uid 1000 owns it; host permissions are never changed.
def event_hub_socket_mount(host_socket: Path) -> list[str]:
    owner_uid = host_socket.stat().st_uid
    if owner_uid == ROLE_CONTAINER_UID:
        return ["--mount", f"type=bind,source={host_socket},target={CONTAINER_EVENT_HUB_SOCKET},readonly"]
    logger.warning(
        "Event hub socket %s is not readable by role containers: owned by uid %d, role containers run as uid %d.",
        host_socket,
        owner_uid,
        ROLE_CONTAINER_UID,
    )
    return []
