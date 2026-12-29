from __future__ import annotations

_AGENT_AFFIXES = ("-agent", "agent-")


def normalise_agent_id(name: str) -> str:
    agent_id = name.strip().lower()
    for affix in _AGENT_AFFIXES:
        agent_id = agent_id.replace(affix, "")
    return agent_id
