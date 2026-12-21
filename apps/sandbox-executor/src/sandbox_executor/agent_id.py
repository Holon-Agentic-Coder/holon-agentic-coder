from __future__ import annotations


def normalise_agent_id(name: str) -> str:
    trimmed = name.strip().lower()
    return trimmed.replace("-agent", "").replace("agent-", "")
