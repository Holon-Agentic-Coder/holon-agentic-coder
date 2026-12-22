from __future__ import annotations

import json
import re
from dataclasses import dataclass

from sandbox_executor.attribution_check import is_attribution_line
from sandbox_executor.flow.github.merge_method import REPO_SETTINGS_API_PATH, MergeMethodRunner
from sandbox_executor.redaction import redact_then_truncate

_COMMIT_ID_PATTERN = re.compile(r"[0-9a-f]{40,64}")
_MAX_QUOTED_CHARS = 300


@dataclass(frozen=True)
class MergeMessage:
    subject: str
    body: str


def compose_merge_message(number: int | str, title: str | None, head_branch: str, head_sha: str) -> MergeMessage:
    single_line_title = " ".join((title or "").split())
    return MergeMessage(
        subject=f"{single_line_title or f'Merge {head_branch}'} (#{number})",
        body=f"Merges pull request #{number} from {head_branch} at {head_sha}.",
    )


def _first_attribution_line(text: str) -> str | None:
    return next((line for line in text.splitlines() if is_attribution_line(line)), None)


def _quoted(text: str) -> str:
    return repr(redact_then_truncate(text.strip(), _MAX_QUOTED_CHARS))


def merge_message_refusal(message: MergeMessage) -> str | None:
    for part, text in (("subject", message.subject), ("body", message.body)):
        if not text.strip():
            return f"refusing gh pr merge with a blank {part}"
        attribution = _first_attribution_line(text)
        if attribution is not None:
            return f"refusing gh pr merge: the {part} carries the attribution line {_quoted(attribution)}"
    return None


def _commit_message_in(stdout: str | None) -> str | None:
    try:
        payload = json.loads(stdout or "")
    except ValueError:
        return None
    commit = payload.get("commit") if isinstance(payload, dict) else None
    message = commit.get("message") if isinstance(commit, dict) else None
    return message if isinstance(message, str) and message.strip() else None


def _read_commit_message(repo_dir: str, commit: str, runner: MergeMethodRunner) -> tuple[str | None, str]:
    proc = runner(["api", f"{REPO_SETTINGS_API_PATH}/commits/{commit}"], repo_dir)
    if proc.returncode != 0:
        detail = redact_then_truncate((proc.stderr or "").strip(), _MAX_QUOTED_CHARS)
        return None, detail or f"exit code {proc.returncode}"
    return _commit_message_in(proc.stdout), "gh api returned no commit message"


def merged_message_error(
    repo_dir: str, pr_number: int | str | None, commit: str | None, runner: MergeMethodRunner
) -> str | None:
    if not commit:
        return f"PR #{pr_number} is merged, but its commit message could not be read: gh reported no merge commit id"
    if not _COMMIT_ID_PATTERN.fullmatch(commit):
        return (
            f"PR #{pr_number} is merged, but its commit message could not be read: "
            f"{_quoted(commit)} is not a commit id"
        )
    message, cause = _read_commit_message(repo_dir, commit, runner)
    if message is None:
        return f"PR #{pr_number} is merged as {commit}, but its commit message could not be read: {cause}"
    attribution = _first_attribution_line(message)
    if attribution is None:
        return None
    return f"PR #{pr_number} is merged as {commit}, but its message carries the attribution line {_quoted(attribution)}"
