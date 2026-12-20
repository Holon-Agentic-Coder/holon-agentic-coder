import os
import stat

from sandbox_executor.env_resolve import env_value
from sandbox_executor.github_token import (
    CommandRunner as CommandRunner,
)
from sandbox_executor.env_resolve import env_value
from sandbox_executor.github_token import (
    _run_gh as _run_gh,
)
from sandbox_executor.env_resolve import env_value
from sandbox_executor.github_token import (
    resolve_github_token as resolve_github_token,
)
from sandbox_executor.launcher.antigravity_mounts import antigravity_session_mounts as antigravity_session_mounts
from sandbox_executor.launcher.pi_mounts import get_pi_mounts as get_pi_mounts
from sandbox_executor.runners import runner_spec_for

ENV_EVENT_HUB_SOCKET = "HOLON_EVENT_HUB_SOCKET"
DEFAULT_EVENT_HUB_READ_SOCKET = "~/.holon/event-hub.sock"
CONTAINER_EVENT_HUB_SOCKET = "/run/holon/event-hub.sock"

# why: --add-host only overrides name resolution inside the container; a direct request to 169.254.169.254 is not
# why: blocked, and a per-container network-level block needs a host firewall rule a plain docker run cannot set.
BLOCKED_METADATA_HOSTS: list[str] = [
    "169.254.169.254",
    "metadata.google.internal",
    "instance-data",
]
SINKHOLE_IP: str = "127.0.0.1"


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


def find_github_token() -> str | None:
    return resolve_github_token()[0]


def get_agent_session_mounts(agent_id: str) -> list[str]:
    spec = runner_spec_for(agent_id)
    return [] if spec is None else spec.build_session_mounts(os.path.expanduser("~"))


def event_hub_socket_mounts() -> list[str]:
    configured = (env_value(ENV_EVENT_HUB_SOCKET) or "").strip()
    host_socket = os.path.expanduser(configured or DEFAULT_EVENT_HUB_READ_SOCKET)
    try:
        st = os.stat(host_socket)
    except OSError:
        return []
    # why: docker bind-mounting a missing path or directory would create a host directory or mount an invalid target
    # why: when the Event Hub daemon is not running.
    if not (stat.S_ISSOCK(st.st_mode) or stat.S_ISREG(st.st_mode)):
        return []
    return ["-v", f"{host_socket}:{CONTAINER_EVENT_HUB_SOCKET}:ro"]
