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

# why: board columns are the only workflow status; spellings are enumerated since label removal is case-sensitive
COLUMN_STATUS_LABELS: frozenset[str] = frozenset(
    {
        "ready",
        "in-progress",
        "in-review",
        "blocked",
        "done",
        "Ready",
        "In progress",
        "In review",
        "Blocked",
        "Done",
    }
)
_ISSUE_VIEW_FIELDS = "state,title,body"
_ISSUE_TEXT_FIELDS = "body,comments"
_MISSING_GH_EXIT_CODE = 127
_OPEN_ISSUE_STATE = "OPEN"
_CLOSED_ISSUE_STATE = "CLOSED"
_MISSING_ISSUE_MARKERS = ("could not resolve to an issue", "no issues found", "HTTP 404")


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

    def blocked_by(self, number: int) -> GhResult:
        endpoint = f"repos/{{owner}}/{{repo}}/issues/{number}/dependencies/blocked_by?per_page=100"
        result = self._spawn(["api", endpoint])
        if not result.ok:
            logger.warning(
                "GitHub was unreachable while reading the blocked-by links of issue #%s; continuing: %s",
                number,
                result.output,
            )
        return result

    def body_and_comments(self, number: int) -> list[str] | None:
        result = self._spawn(["issue", "view", str(number), "--json", _ISSUE_TEXT_FIELDS])
        texts = _issue_texts(_viewed_issue(result) or {})
        if texts is None:
            logger.warning("Could not read the body and comments of GitHub issue #%s: %s", number, result.output)
        return texts


def _issue_texts(issue: dict[str, Any]) -> list[str] | None:
    comments = issue.get("comments")
    if not isinstance(comments, list):
        return None
    texts = [issue.get("body"), *(comment.get("body") if isinstance(comment, dict) else None for comment in comments)]
    readable = [text for text in texts if isinstance(text, str)]
    return readable if len(readable) == len(texts) else None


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
    result = issues._spawn(["issue", "view", str(number), "--json", _ISSUE_VIEW_FIELDS])
    if (issue := _viewed_issue(result)) is not None:
        return _open_issue_context(issue, number)
    if result.available and _mentions(result.output, _MISSING_ISSUE_MARKERS):
        return None, f"GitHub issue #{number} does not exist in the target repository."
    logger.warning(
        "GitHub was unreachable while validating work_item #%s; continuing without issue context: %s",
        number,
        result.output,
    )
    return None, None


def _label_names(result: GhResult) -> list[str] | None:
    labels = (_viewed_issue(result) or {}).get("labels")
    if not isinstance(labels, list):
        return None
    return [str(label["name"]) for label in labels if isinstance(label, dict) and "name" in label]


def _report_label_failure(action: str, number: int, label: str, result: GhResult) -> bool:
    if result.ok:
        return True
    logger.warning("Could not %s the '%s' label on GitHub issue #%s: %s", action, label, number, result.output)
    return False


# why: only the maintainer's merge closes the issue, so the abandon/scrap path never calls 'gh issue close'
def release_work_item(issues: GitHubIssues, number: int) -> bool:
    read = issues._spawn(["issue", "view", str(number), "--json", "labels"])
    names = _label_names(read)
    if names is None:
        logger.warning("Could not read the column status labels on GitHub issue #%s: %s", number, read.output)
        return False
    stale = [name for name in names if name in COLUMN_STATUS_LABELS]
    removal_args = [(label, ["issue", "edit", str(number), "--remove-label", label]) for label in stale]
    removals = [_report_label_failure("remove", number, label, issues._spawn(args)) for label, args in removal_args]
    return all(removals)
