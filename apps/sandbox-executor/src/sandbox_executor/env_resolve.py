from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import overload

from sandbox_executor import env_registry

logger = logging.getLogger(__name__)


# why: a KeyError, not a ValueError, so the `except ValueError` around numeric parsing at call sites never swallows a
# why: misspelt name and silently turns it into the default.
class UnregisteredEnvironmentVariable(KeyError):
    pass


# why: the pi CLI owns this name, so it cannot take the HOLON_ prefix or a row in the HOLON registry.
RUNNER_OWNED_EXTERNAL_NAMES = frozenset({"PI_CODING_AGENT_DIR"})

_KNOWN_NAMES = frozenset(variable.name for variable in env_registry.ENVIRONMENT_VARIABLES) | RUNNER_OWNED_EXTERNAL_NAMES

_TRUTHY_VALUES = ("1", "true", "yes", "on")


@overload
def env_value(name: str, default: str, *, env: Mapping[str, str] | None = None) -> str: ...


@overload
def env_value(name: str, default: None = None, *, env: Mapping[str, str] | None = None) -> str | None: ...


def env_value(name: str, default: str | None = None, *, env: Mapping[str, str] | None = None) -> str | None:
    if name not in _KNOWN_NAMES:
        raise UnregisteredEnvironmentVariable(name)
    source_env = os.environ if env is None else env
    if name in source_env:
        logger.debug("%s resolved from environment", name)
        return source_env[name]
    logger.debug("%s resolved from default", name)
    return default


def is_truthy(raw: str | None) -> bool:
    return raw is not None and raw.strip().lower() in _TRUTHY_VALUES


def env_flag(name: str, *, env: Mapping[str, str] | None = None) -> bool:
    raw = env_value(name, env=env)
    return is_truthy(raw)
