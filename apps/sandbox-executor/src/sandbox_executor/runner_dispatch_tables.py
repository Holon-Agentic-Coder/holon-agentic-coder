from __future__ import annotations

from sandbox_executor.runners import RUNNER_SPECS

_AGENT_SUFFIX = "-agent"
# why: turn logs can name agent CLIs that holon does not register as runners.
_UNREGISTERED_RUNNER_COMMANDS = frozenset({"gemini", "aider", "cursor"})

LONG_THINKING_AGENT_IDS = frozenset(
    agent_id
    for spec in RUNNER_SPECS.values()
    if spec.long_thinking
    for agent_id in (spec.agent_id, spec.agent_id + _AGENT_SUFFIX)
)
RECOGNISED_RUNNER_COMMANDS = _UNREGISTERED_RUNNER_COMMANDS | frozenset(
    name for spec in RUNNER_SPECS.values() for name in spec.turn_command_names
)
WRAPPED_AGENT_PROCESS_NAMES = frozenset(name for spec in RUNNER_SPECS.values() for name in spec.wrapped_process_names)
