import re

import sandbox_executor.launcher.container_env as container_env
from sandbox_executor.env_resolve import env_value

ENV_CONTAINER_CPU_LIMIT = "HOLON_CONTAINER_CPU_LIMIT"
DEFAULT_CPU_LIMIT = "2"
# why: Docker --cpus accepts sub-1 counts such as 0.5, so a value counts as positive when it carries
# why: a non-zero digit in its whole or fraction part rather than requiring a whole part of at least 1
_POSITIVE_CPU_COUNT = re.compile(r"(?:[1-9][0-9]*(?:\.[0-9]+)?|0\.[0-9]*[1-9][0-9]*)")


def container_cpu_limit() -> str:
    configured = (env_value(ENV_CONTAINER_CPU_LIMIT) or "").strip()
    if not configured:
        return DEFAULT_CPU_LIMIT
    if not _POSITIVE_CPU_COUNT.fullmatch(configured):
        raise container_env.InvalidContainerSetting(
            f"{ENV_CONTAINER_CPU_LIMIT}={configured!r} is not a Docker CPU count "
            "(a positive decimal or integer, for example 2 or 2.5)"
        )
    return configured
