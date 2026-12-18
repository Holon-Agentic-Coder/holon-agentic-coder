from __future__ import annotations

import re

# why: 'pull/N' must also match inside 'owner/repo/pull/N' GitHub PR URLs, where it follows a '/'.
# why: that alternative therefore excludes only word characters and dashes, not the shared '(?<![\w/])'.
BLOCKER_TOKEN = re.compile(
    r"(?<![\w/])(?P<pr>PR\s*#|PR-|pull/)(?P<prnum>\d+)"
    r"|(?<![\w-])pull/(?P<url_prnum>\d+)"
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
    if (pr_number := match.group("prnum")) is not None:
        return f"PR#{pr_number}"
    if (url_pr_number := match.group("url_prnum")) is not None:
        return f"PR#{url_pr_number}"
    if match.group("issue") is not None:
        return f"{match.group('repo')}#{match.group('issue')}"
    return match.group()
