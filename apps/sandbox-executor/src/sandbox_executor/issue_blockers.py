from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

from sandbox_executor.flow.github.issues import GitHubIssues

logger = logging.getLogger(__name__)

_OPEN_BLOCKER_STATE = "open"


def _repository_reference(repository_url: Any, number: Any) -> str | None:
    if not isinstance(repository_url, str):
        return None
    segments = [segment for segment in repository_url.split("/") if segment]
    if len(segments) < 2:
        return None
    return f"{segments[-2]}/{segments[-1]}#{number}"


def _open_blocker_reference(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None
    if entry.get("number") is None or entry.get("repository_url") is None:
        return None
    if str(entry.get("state") or "").lower() != _OPEN_BLOCKER_STATE:
        return None
    return _repository_reference(entry["repository_url"], entry["number"])


def open_blockers(payload: str) -> list[str]:
    if not payload or not payload.strip():
        return []
    try:
        data = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    return [reference for reference in (_open_blocker_reference(entry) for entry in data) if reference is not None]


def load_open_blockers(issues: GitHubIssues, number: int) -> list[str]:
    result = issues.blocked_by(number)
    if not result.ok:
        logger.warning(
            "GitHub was unreachable while reading the blocked-by links of issue #%s; continuing: %s",
            number,
            result.output,
        )
        return []
    return open_blockers(result.stdout)


def blockers_refusal(qualified: str, blockers: Sequence[str]) -> str | None:
    if not blockers:
        return None
    return (
        f"Error: --issue {qualified} is blocked by open {', '.join(blockers)}; "
        "finish or close them first, or pass an intent file."
    )
