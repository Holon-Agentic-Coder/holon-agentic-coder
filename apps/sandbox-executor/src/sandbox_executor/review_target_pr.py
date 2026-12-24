from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.github_rate_limit_wait import GitHubRateLimitWait
from sandbox_executor.redaction import redact_agent_secrets

PR_VIEW_FIELDS = "number,headRefName,headRefOid,baseRefName,title,body"
GH_TIMEOUT_SECONDS = 60

_PR_URL = re.compile(r"^https://github\.com/[^/\s]+/[^/\s]+/pull/(\d+)(?:[/?#].*)?$")

RunGh = Callable[[list[str], str | None], "subprocess.CompletedProcess[str]"]


class ReviewTargetError(RuntimeError):
    def __init__(self, message: str) -> None:
        redacted_message = redact_agent_secrets(message)
        super().__init__(redacted_message)


@dataclass(frozen=True)
class ReviewTarget:
    raw: str
    head_branch: str
    head_sha: str
    pr_number: int | None = None
    title: str | None = None
    body: str | None = None
    base_branch: str | None = None

    @property
    def is_pr(self) -> bool:
        return self.pr_number is not None


def is_pr_reference(target: str) -> bool:
    cleaned_target = target.strip()
    return cleaned_target.isdigit() or bool(_PR_URL.match(cleaned_target))


def _default_run_gh(argv: list[str], cwd: str | None) -> subprocess.CompletedProcess[str]:
    if shutil.which("gh") is None:
        raise ReviewTargetError("gh is not available on PATH, so the pull request head cannot be resolved")
    return GitHubRateLimitWait(subprocess.run)(
        argv, cwd=cwd, capture_output=True, text=True, check=False, timeout=GH_TIMEOUT_SECONDS
    )


def _pr_number(target: str) -> int:
    match = _PR_URL.match(target)
    return int(match.group(1) if match else target)


def _parse_pr_view_payload(target: str, stdout: str) -> dict[str, Any]:
    try:
        pr_payload: Any = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ReviewTargetError(f"gh pr view {target} returned invalid JSON") from exc
    if not isinstance(pr_payload, dict):
        raise ReviewTargetError(f"gh pr view {target} returned an unexpected payload")
    return pr_payload


def _resolve_pr(repo_dir: str, target: str, run_gh: RunGh) -> ReviewTarget:
    argv = ["gh", "pr", "view", target, "--json", PR_VIEW_FIELDS]
    try:
        proc = run_gh(argv, repo_dir)
    except subprocess.TimeoutExpired as exc:
        raise ReviewTargetError(f"gh pr view {target} timed out after {exc.timeout}s") from exc
    except OSError as exc:
        raise ReviewTargetError(f"gh pr view {target} could not run: {exc}") from exc
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
        raise ReviewTargetError(f"gh pr view {target} failed: {stderr}")
    pr_payload = _parse_pr_view_payload(target, proc.stdout or "")
    head_branch = str(pr_payload.get("headRefName") or "").strip()
    head_sha = str(pr_payload.get("headRefOid") or "").strip()
    if not head_branch or not head_sha:
        raise ReviewTargetError(f"gh pr view {target} reported no head branch or head SHA")
    raw_number = pr_payload.get("number")
    resolved_pr_number = int(str(raw_number)) if str(raw_number or "").isdigit() else _pr_number(target)
    base_branch = str(pr_payload.get("baseRefName") or "").strip() or None
    return ReviewTarget(
        raw=target,
        head_branch=head_branch,
        head_sha=head_sha,
        pr_number=resolved_pr_number,
        title=pr_payload.get("title"),
        body=pr_payload.get("body"),
        base_branch=base_branch,
    )
