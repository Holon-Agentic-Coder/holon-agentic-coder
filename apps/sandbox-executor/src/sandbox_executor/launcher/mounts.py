import os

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
from sandbox_executor.runners import runner_spec_for

# why: --add-host only overrides name resolution inside the container; a direct request to 169.254.169.254 is not
# why: blocked, and a per-container network-level block needs a host firewall rule a plain docker run cannot set.
BLOCKED_METADATA_HOSTS: list[str] = [
    "169.254.169.254",
    "metadata.google.internal",
    "instance-data",
]
SINKHOLE_IP: str = "127.0.0.1"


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
