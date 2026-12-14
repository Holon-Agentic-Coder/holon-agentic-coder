from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.redaction import redact_agent_secrets

logger = logging.getLogger(__name__)

IN_PROGRESS_LABEL = "in-progress"
_ISSUE_VIEW_FIELDS = "number,state,title,body"
_OPEN_ISSUE_STATE = "OPEN"
_ABSENT_ISSUE_MARKERS = ("not found", "could not find", "does not exist", "http 404")


@dataclass(frozen=True)
class WorkItemIssue:
    number: int
    state: str
    title: str
    body: str

    @property
    def context(self) -> dict[str, Any]:
        return {"number": self.number, "state": self.state, "title": self.title, "body": self.body}


@dataclass(frozen=True)
class WorkItemVerdict:
    issue: WorkItemIssue | None = None
    failure: str | None = None
    outage: str | None = None


def valid_work_item(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def work_item_error(value: Any) -> str:
    return f"work_item {value!r} is invalid: it must be a positive GitHub issue number."


def lookup_work_item(adapter: GitHubAdapter, number: int) -> WorkItemVerdict:
    if not adapter.available:
        return WorkItemVerdict(outage=f"gh CLI is unavailable; GitHub issue #{number} was not validated.")
    return _view_verdict(adapter.gh(["issue", "view", str(number), "--json", _ISSUE_VIEW_FIELDS]), number)


def _view_verdict(proc: subprocess.CompletedProcess[str], number: int) -> WorkItemVerdict:
    if proc.returncode != 0:
        return _absent_or_unreachable(proc, number)
    data = parse_gh_json(proc.stdout)
    if not isinstance(data, dict):
        return WorkItemVerdict(outage=f"GitHub issue #{number} returned unusable gh output.")
    state = str(data.get("state") or "").upper()
    if state != _OPEN_ISSUE_STATE:
        return WorkItemVerdict(
            failure=f"GitHub issue #{number} is {state.lower() or 'unknown'}; work_item must name an open issue."
        )
    issue = WorkItemIssue(number, state, str(data.get("title") or ""), str(data.get("body") or ""))
    return WorkItemVerdict(issue=issue)


def _absent_or_unreachable(proc: subprocess.CompletedProcess[str], number: int) -> WorkItemVerdict:
    detail = redact_agent_secrets(proc.stderr or proc.stdout or "").strip()
    if any(marker in detail.lower() for marker in _ABSENT_ISSUE_MARKERS):
        return WorkItemVerdict(failure=f"GitHub issue #{number} does not exist in the target repository.")
    reason = detail or "gh issue view failed"
    return WorkItemVerdict(outage=f"GitHub issue #{number} could not be checked against GitHub: {reason}")


def mark_work_item_in_progress(adapter: GitHubAdapter, number: int) -> str | None:
    return _edit_in_progress_label(adapter, number, "--add-label")


def clear_work_item_in_progress(adapter: GitHubAdapter, number: int) -> str | None:
    return _edit_in_progress_label(adapter, number, "--remove-label")


def _edit_in_progress_label(adapter: GitHubAdapter, number: int, flag: str) -> str | None:
    if not adapter.available:
        return f"gh CLI is unavailable; the '{IN_PROGRESS_LABEL}' label on issue #{number} is unchanged."
    proc = adapter.gh(["issue", "edit", str(number), flag, IN_PROGRESS_LABEL])
    if proc.returncode == 0:
        return None
    return redact_agent_secrets(proc.stderr or proc.stdout or f"gh issue edit failed for issue #{number}").strip()


def abandon_work_item(
    intent_data: Mapping[str, Any],
    repo_dir: str,
    *,
    log: Callable[[str], None] | None = None,
) -> str | None:
    number = valid_work_item(intent_data.get("work_item"))
    if number is None:
        return None
    warning = clear_work_item_in_progress(GitHubAdapter(repo_dir), number)
    if warning is not None:
        (log or logger.warning)(f"WARNING: abandoned flow left issue #{number} marked '{IN_PROGRESS_LABEL}': {warning}")
    return warning
