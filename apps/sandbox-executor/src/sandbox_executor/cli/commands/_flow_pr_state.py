from __future__ import annotations

import json
import logging
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

from sandbox_executor.github_rate_limit_wait import GitHubRateLimitWait

logger = logging.getLogger(__name__)

_GH_TIMEOUT_SECONDS = 15


def _parse_pr_state(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    if str(payload.get("state") or "").upper() == "MERGED":
        return "merged"
    queue_entry = payload.get("mergeQueueEntry")
    if isinstance(queue_entry, dict) and bool(queue_entry):
        return "queued"
    return None


def pr_merge_or_queued_state(
    repo_dir: str,
    branch: str,
    *,
    gh_runner: Callable[..., Any] | None = None,
) -> str | None:
    if gh_runner is None and shutil.which("gh") is None:
        return None
    runner = GitHubRateLimitWait(gh_runner or subprocess.run)
    try:
        proc = runner(
            ["gh", "pr", "view", branch, "--json", "state,mergeQueueEntry"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
            timeout=_GH_TIMEOUT_SECONDS,
        )
        if getattr(proc, "returncode", 1) != 0:
            return None
        payload = json.loads(str(getattr(proc, "stdout", "") or ""))
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError, TypeError) as exc:
        logger.debug("PR merge/queue lookup failed for %s (%s): %s", branch, type(exc).__name__, exc)
        return None
    return _parse_pr_state(payload)
