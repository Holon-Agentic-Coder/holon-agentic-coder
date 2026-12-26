from __future__ import annotations

import subprocess
from collections.abc import Callable
from typing import Any

from sandbox_executor.git import GitCommandError
from sandbox_executor.git_object_retry import is_unreadable_object_text
from sandbox_executor.ledger import read_merged_rows_at_ref


def read_ledger_rows(
    source: str, head_sha: str, ledger_name: str, git: Callable[..., subprocess.CompletedProcess[str]]
) -> list[dict[str, Any]]:
    lost_reads: list[Exception] = []

    def remembering_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        try:
            result = git(args, **kwargs)
        except TimeoutError as error:
            lost_reads.append(error)
            raise
        if result.returncode != 0 and is_unreadable_object_text(result.stderr or ""):
            lost_reads.append(GitCommandError(result.returncode, " ".join(args), result.stderr))
        return result

    try:
        rows = read_merged_rows_at_ref(source, head_sha, ledger_name, git=remembering_git)
    except (GitCommandError, RuntimeError, OSError, ValueError):
        rows = []
    # why: the ledger reader turns a failed read into "no rows", which would silently copy fewer refs
    if lost_reads:
        raise lost_reads[0]
    return rows
