from __future__ import annotations

import logging
import re

from sandbox_executor.flow.review.sync_scope import format_conflict_block_reason
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.flow.target_sync_result import SyncResult
from sandbox_executor.git import GitCommandError, redact_agent_secrets, run_git

logger = logging.getLogger(__name__)

_MAX_COMMITS_PER_FILE = 3
_MAX_FILES = 10
_MAX_HALT_CHARS = 1800
_MAX_REASON_CHARS = 900
_PR_SUBJECT = re.compile(r"Merge pull request #([0-9]{1,9}) from .*|.*\(#([0-9]{1,9})\)", re.DOTALL)
_UNLISTED_PATH_CHAR = re.compile(r"[^\w ./@+-]")


def _unresolved_paths(result: SyncResult) -> list[str]:
    resolved = {path for path, _, _ in result.resolutions}
    unresolved_code = [path for path in result.code_paths if path not in resolved]
    return unresolved_code or [path for path in result.conflicted_paths if path not in resolved]


def _commit_name(log_line: str) -> str:
    short_sha, _, subject = log_line.partition(" ")
    match = _PR_SUBJECT.fullmatch(subject)
    return f"PR #{match[1] or match[2]}" if match else f"commit {short_sha}"


def _file_origin(worktree: str, probe: TargetProbe, path: str) -> str:
    log = run_git(
        [
            "--literal-pathspecs",
            "log",
            "--first-parent",
            "--format=%h %s",
            f"{probe.merge_base}..{probe.target_sha}",
            "--",
            path,
        ],
        cwd=worktree,
    )
    names = list(dict.fromkeys(_commit_name(line) for line in log.stdout.split("\n") if line))
    if not names:
        return ""
    rest = len(names) - _MAX_COMMITS_PER_FILE
    more = f" and {rest} more" if rest > 0 else ""
    return f"{_UNLISTED_PATH_CHAR.sub('?', path)} ({', '.join(names[:_MAX_COMMITS_PER_FILE])}{more})"


def _file_origins(worktree: str, probe: TargetProbe | None, paths: list[str]) -> list[str]:
    if probe is None or not probe.merge_base:
        logger.warning("The conflict halt names no pull request: the target sync has no probe with a merge base")
        return []
    try:
        origins = [_file_origin(worktree, probe, path) for path in paths[:_MAX_FILES]]
    except (GitCommandError, TimeoutError) as exc:
        logger.warning("The conflict halt names no pull request: the log of the target branch failed: %s", exc)
        return []
    return [origin for origin in origins if origin]


def _origins_within(origins: list[str], path_count: int, target_branch: str, max_chars: int) -> str:
    for shown in range(len(origins), 0, -1):
        rest = path_count - shown
        more = f" and {rest} more files" if rest else ""
        text = f"; changed on {target_branch} by: {', '.join(origins[:shown])}{more}"
        if len(text) <= max_chars:
            return text
    return ""


def _conflict_halt_reason(worktree: str, result: SyncResult, branch: str, target_branch: str) -> str:
    reason = format_conflict_block_reason(result, target_branch)
    paths = _unresolved_paths(result)
    if not paths:
        return reason
    next_step = (
        f". Next step: merge '{target_branch}' into '{branch}' by hand, settle these files, push, and resume with "
        "holon flow --checkpoint <the flow checkpoint> --from-stage review"
    )
    if len(reason) > _MAX_REASON_CHARS:
        # why: redact before cutting, so a secret cut at the boundary cannot slip past the redaction patterns.
        reason = f"{redact_agent_secrets(reason)[:_MAX_REASON_CHARS]}..."
    origins = _file_origins(worktree, result.probe, paths)
    room = _MAX_HALT_CHARS - len(reason) - len(next_step)
    return f"{reason}{_origins_within(origins, len(paths), target_branch, room)}{next_step}"
