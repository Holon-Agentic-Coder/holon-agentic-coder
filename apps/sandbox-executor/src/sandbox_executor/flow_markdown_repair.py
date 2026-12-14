from __future__ import annotations

import logging
import os
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from sandbox_executor import calibration_format, plan_paths
from sandbox_executor.execution_notes_format import own_execution_notes_for_branch
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_then_truncate

logger = logging.getLogger(__name__)

REPAIR_COMMIT_MESSAGE = "style(plan): format the flow's own plan and execution notes for lint-md"
REPAIR_REASON_LIMIT = 500
LOCK_RETRY_MAX_ATTEMPTS = 3
LOCK_RETRY_BASE_DELAY_SECONDS = 0.5


def _is_transient_index_lock(result: subprocess.CompletedProcess[str]) -> bool:
    output = f"{result.stderr or ''}{result.stdout or ''}"
    return "index.lock" in output and ("File exists" in output or "Unable to create" in output)


def _index_lock_delay_seconds(attempt: int) -> float:
    return LOCK_RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1))


def _run_repair_commit(
    target_worktree: str, changed: list[str], git_env: Mapping[str, str]
) -> subprocess.CompletedProcess[str]:
    commit_env = {**os.environ, **git_env}
    add = run_git(["add", "--", *changed], cwd=target_worktree, check=False)
    if add.returncode != 0:
        return add
    return run_git(
        ["commit", "-q", "-m", REPAIR_COMMIT_MESSAGE, "--", *changed],
        cwd=target_worktree,
        check=False,
        env=commit_env,
    )


def repair_flow_markdown(
    target_worktree: str,
    execution_branch: str,
    *,
    dry_run: bool,
    push: Callable[[], None],
    git_env: Mapping[str, str],
) -> list[str]:
    if dry_run:
        return []
    own_paths = _existing(target_worktree, _own_markdown_paths(execution_branch))
    if not own_paths:
        return []
    try:
        return _format_commit_and_push(target_worktree, own_paths, push, git_env)
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        logger.warning("Skipped the flow markdown repair: %s", redact_then_truncate(str(exc), REPAIR_REASON_LIMIT))
        return []


def _own_markdown_paths(execution_branch: str) -> list[str]:
    candidates = (plan_paths.plan_file_for_branch(execution_branch), own_execution_notes_for_branch(execution_branch))
    return list(dict.fromkeys(rel for rel in candidates if rel))


def _existing(target_worktree: str, paths: list[str]) -> list[str]:
    return [rel for rel in paths if Path(target_worktree, rel).is_file()]


def _format_commit_and_push(
    target_worktree: str, own_paths: list[str], push: Callable[[], None], git_env: Mapping[str, str]
) -> list[str]:
    pre_repair_head = run_git(["rev-parse", "HEAD"], cwd=target_worktree).stdout.strip()
    changed = [rel for rel in own_paths if _format_changed(target_worktree, rel)]
    if not changed:
        logger.info("The flow's own markdown already passes the repository Prettier check: %s", own_paths)
        return []
    commit_error = _commit_repair(target_worktree, changed, git_env)
    if commit_error is not None:
        logger.warning("Could not commit the flow markdown repair of %s: %s", changed, commit_error)
        return []
    if not _push_repair(target_worktree, pre_repair_head, push):
        return []
    logger.info("Formatted, committed and pushed the flow's own markdown: %s", changed)
    return changed


def _format_changed(target_worktree: str, rel: str) -> bool:
    markdown = Path(target_worktree, rel)
    before = markdown.read_bytes()
    reason = calibration_format.repository_prettier_failure(rel, target_worktree)
    if reason is not None:
        logger.warning(
            "Repository Prettier could not format %s: %s", rel, redact_then_truncate(reason, REPAIR_REASON_LIMIT)
        )
    return markdown.read_bytes() != before


def _commit_repair(
    target_worktree: str,
    changed: list[str],
    git_env: Mapping[str, str],
    *,
    max_attempts: int = LOCK_RETRY_MAX_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> str | None:
    for attempt in range(1, max_attempts + 1):
        commit = _run_repair_commit(target_worktree, changed, git_env)
        if commit.returncode == 0:
            return None
        if not _is_transient_index_lock(commit):
            break
        if attempt < max_attempts:
            delay = _index_lock_delay_seconds(attempt)
            logger.warning(
                "Git index.lock contention on the repair commit; retrying after %s second(s): %s",
                delay,
                redact_then_truncate((commit.stderr or commit.stdout).strip(), REPAIR_REASON_LIMIT),
            )
            sleep(delay)
            continue
        logger.error("Git index.lock contention persisted after %d repair commit attempts", max_attempts)
    run_git(["checkout", "HEAD", "--", *changed], cwd=target_worktree, check=False)
    return redact_then_truncate((commit.stderr or commit.stdout).strip(), REPAIR_REASON_LIMIT)


def _push_repair(target_worktree: str, pre_repair_head: str, push: Callable[[], None]) -> bool:
    try:
        push()
    except (RuntimeError, OSError) as exc:
        logger.warning(
            "Could not push the flow markdown repair; rolling it back: %s",
            redact_then_truncate(str(exc), REPAIR_REASON_LIMIT),
        )
        # why: an unpushed non-ledger commit on the tip makes the later Stage 4 ledger-only pushes refuse to push.
        run_git(["reset", "-q", "--keep", pre_repair_head], cwd=target_worktree, check=False)
        return False
    return True
