# why: data only, kept in two-way agreement with docs/environment_variables.md by tests/test_environment_reference.py;
# why: only env_resolve imports it at runtime, to check read names; config_env.is_secret_key owns secret names.
from __future__ import annotations

from sandbox_executor.env_registry_agent import AGENT_ENVIRONMENT_VARIABLES
from sandbox_executor.env_registry_budget_proxy import BUDGET_PROXY_ENVIRONMENT_VARIABLES
from sandbox_executor.env_registry_model import Area, EnvironmentVariable
from sandbox_executor.env_registry_runtime import RUNTIME_ENVIRONMENT_VARIABLES
from sandbox_executor.env_registry_workflow import WORKFLOW_ENVIRONMENT_VARIABLES

__all__ = [
    "ENVIRONMENT_VARIABLES",
    "Area",
    "EnvironmentVariable",
    "by_area",
    "registry_names",
]

ENVIRONMENT_VARIABLES: tuple[EnvironmentVariable, ...] = (
    *AGENT_ENVIRONMENT_VARIABLES,
    *RUNTIME_ENVIRONMENT_VARIABLES,
    *BUDGET_PROXY_ENVIRONMENT_VARIABLES,
    *WORKFLOW_ENVIRONMENT_VARIABLES,
)


def registry_names() -> frozenset[str]:
    return frozenset(variable.name for variable in ENVIRONMENT_VARIABLES)


def by_area() -> dict[Area, tuple[EnvironmentVariable, ...]]:
    return {area: tuple(v for v in ENVIRONMENT_VARIABLES if v.area is area) for area in Area}
