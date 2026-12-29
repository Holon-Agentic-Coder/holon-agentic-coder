from __future__ import annotations

import subprocess
from typing import Any

from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.review_ensemble_copy_git import GitRunner, failed_read


def read_ledger_rows(source: str, head_sha: str, ledger_name: str, git: GitRunner) -> list[dict[str, Any]]:
    lost_reads: list[OSError] = []

    def is_absent_file(args: list[str]) -> bool:
        if args[0] != "show":
            return False
        revision, _, path = args[-1].partition(":")
        # why: git show exits with the same code for a file that is absent and for one it could not read
        listed = git(["ls-tree", "--full-tree", "--name-only", revision, "--", path], cwd=source, check=True)
        return not listed.stdout.strip()

    def remembering_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        try:
            result = git(args, **kwargs)
            if result.returncode != 0 and not is_absent_file(args):
                raise failed_read(args, result)
        except OSError as error:
            lost_reads.append(error)
            raise
        return result

    try:
        rows = read_merged_rows_at_ref(source, head_sha, ledger_name, git=remembering_git)
    except ValueError:
        rows = []
    # why: the ledger reader turns a failed read into "no rows", which would silently copy fewer refs
    if lost_reads:
        raise lost_reads[0]
    return rows
