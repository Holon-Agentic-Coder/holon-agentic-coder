import re

import sandbox_executor.launcher.container_env as container_env
from sandbox_executor.env_resolve import env_value

ENV_CONTAINER_CPU_LIMIT = "HOLON_CONTAINER_CPU_LIMIT"
DEFAULT_CPU_LIMIT = "2"
_DOCKER_CPU_SIZE = re.compile(r"[0-9]+(\.[0-9]+)?")


def container_cpu_limit() -> str:
    configured = (env_value(ENV_CONTAINER_CPU_LIMIT) or "").strip()
    if not configured:
        return DEFAULT_CPU_LIMIT
    if not (_DOCKER_CPU_SIZE.fullmatch(configured) and float(configured) > 0):
        raise container_env.InvalidContainerSetting(
            f"{ENV_CONTAINER_CPU_LIMIT}={configured!r} is not a Docker CPU limit "
            "(a positive decimal or integer, for example 2 or 0.5)"
        )
    return configured
