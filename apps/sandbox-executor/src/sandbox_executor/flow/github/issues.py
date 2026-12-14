from __future__ import annotations

import json
import logging
import shutil
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.adapter_runner import GH_MISSING, GhResult, RunFn, WhichFn
from sandbox_executor.knowledge.records import validated_work_item

logger = logging.getLogger(__name__)

IN_PROGRESS_LABEL = "in-progress"
_ISSUE_VIEW_FIELDS = "state,title,body"
_MISSING_GH_EXIT_CODE = 127
_OPEN_ISSUE_STATE = "OPEN"
_CLOSED_ISSUE_STATE = "CLOSED"
_MISSING_ISSUE_MARKERS = ("could not resolve to an issue", "no issues found", "HTTP 404")
_GITHUB_UNAVAILABLE_MARKERS = (
    "authentication",
    "unauthorized",
    "forbidden",
    "rate limit",
    "HTTP 401",
    "HTTP 403",
    "HTTP 429",
    "HTTP 5",
    "could not connect",
    "connection reset",
    "connection refused",
    "timed out",
    "no host",
)


def work_item_validation_error(value: Any) -> str | None:
    try:
        validated_work_item(value)
    except ValueError as exc:
        return str(exc)
    return None


@dataclass(frozen=True)
class GitHubIssues:
    repo_dir: str
    proxy_env: dict[str, str] | None = None
    run: RunFn | None = None
    which: WhichFn | None = None

    def _spawn(self, args: list[str]) -> GhResult:
        if not (self.which or shutil.which)("gh"):
            return GhResult(False, _MISSING_GH_EXIT_CODE, "", GH_MISSING, error=GH_MISSING)
        adapter = GitHubAdapter(self.repo_dir, self.proxy_env, run=self.run, which=self.which)
        completed = adapter.gh(args, self.repo_dir)
        return GhResult(True, completed.returncode, completed.stdout, completed.stderr)

    def view(self, number: int) -> GhResult:
        return self._spawn(["issue", "view", str(number), "--json", _ISSUE_VIEW_FIELDS])

    def add_label(self, number: int) -> GhResult:
        return self._spawn(["issue", "edit", str(number), "--add-label", IN_PROGRESS_LABEL])

    def remove_label(self, number: int) -> GhResult:
        return self._spawn(["issue", "edit", str(number), "--remove-label", IN_PROGRESS_LABEL])


def _mentions(text: str, markers: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in markers)


def _viewed_issue(result: GhResult) -> dict[str, Any] | None:
    if not result.ok or not result.stdout.strip():
        return None
    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _open_issue_context(issue: dict[str, Any], number: int) -> tuple[dict[str, Any] | None, str | None]:
    state = str(issue.get("state") or "").upper()
    if state == _OPEN_ISSUE_STATE:
        return (
            {
                "number": number,
                "title": str(issue.get("title") or ""),
                "body": str(issue.get("body") or ""),
            },
            None,
        )
    if state == _CLOSED_ISSUE_STATE:
        return None, f"GitHub issue #{number} is closed; reopen it or remove 'work_item' from the intent."
    logger.warning("GitHub issue #%s reported an unknown state %r; continuing without issue context.", number, state)
    return None, None


def load_open_issue(issues: GitHubIssues, number: int) -> tuple[dict[str, Any] | None, str | None]:
    result = issues.view(number)
    if (issue := _viewed_issue(result)) is not None:
        return _open_issue_context(issue, number)
    if result.available and not result.error and _mentions(result.output, _MISSING_ISSUE_MARKERS):
        return None, f"GitHub issue #{number} does not exist in the target repository."
    logger.warning(
        "GitHub was unreachable while validating work_item #%s; continuing without issue context: %s",
        number,
        result.output,
    )
    return None, None


def _report_label_failure(action: str, number: int, result: GhResult) -> bool:
    if result.ok:
        return True
    logger.warning(
        "Could not %s the '%s' label on GitHub issue #%s: %s", action, IN_PROGRESS_LABEL, number, result.output
    )
    return False


def mark_work_item_in_progress(issues: GitHubIssues, number: int) -> bool:
    return _report_label_failure("apply", number, issues.add_label(number))


# why: only the maintainer's merge closes the issue, so the abandon/scrap path never calls 'gh issue close'
def release_work_item(issues: GitHubIssues, number: int) -> bool:
    return _report_label_failure("remove", number, issues.remove_label(number))
