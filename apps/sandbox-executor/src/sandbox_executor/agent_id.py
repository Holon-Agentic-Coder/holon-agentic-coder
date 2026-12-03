from __future__ import annotations


def normalise_agent_id(name: str) -> str:
    return name.strip().lower().replace("-agent", "").replace("agent-", "")
