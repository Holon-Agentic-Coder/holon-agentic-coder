from __future__ import annotations

import re

BLOCKER_TOKEN = re.compile(
    r"(?<![\w/])(?P<pr>PR\s*#|PR-|pull/)(?P<prnum>\d+)"
    r"|[A-Za-z0-9_.-]+/(?P<repo>[A-Za-z0-9_.-]+)/issues/(?P<issue>\d+)"
    r"|(?<![\w/])[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+"
    r"|(?<![\w/])[A-Za-z0-9_.-]+#\d+"
    r"|(?<![\w/])#\d+",
    re.IGNORECASE,
)


def blocker_from_text(text: str) -> str | None:
    if not text:
        return None
    match = BLOCKER_TOKEN.search(text)
    if match is None:
        return None
    if match.group("prnum") is not None:
        return f"PR#{match.group('prnum')}"
    if match.group("issue") is not None:
        return f"{match.group('repo')}#{match.group('issue')}"
    return match.group()
