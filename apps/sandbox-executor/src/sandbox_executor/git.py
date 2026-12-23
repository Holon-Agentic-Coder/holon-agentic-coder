from __future__ import annotations

import logging
import subprocess as subprocess
from collections.abc import Callable

from sandbox_executor.git_paths import (
    _BINARY_DIFF_COUNT as _BINARY_DIFF_COUNT,
)
from sandbox_executor.git_paths import (
    EMPTY_DIFF_EXCLUDES as EMPTY_DIFF_EXCLUDES,
)
from sandbox_executor.git_paths import (
    EMPTY_DIFF_FAILURE_REASON as EMPTY_DIFF_FAILURE_REASON,
)
from sandbox_executor.git_paths import (
    EMPTY_DIFF_STATUS as EMPTY_DIFF_STATUS,
)
from sandbox_executor.git_paths import (
    METADATA_PATH_PREFIXES as METADATA_PATH_PREFIXES,
)
from sandbox_executor.git_paths import (
    _is_excluded as _is_excluded,
)
from sandbox_executor.git_paths import (
    _parse_numstat_counts as _parse_numstat_counts,
)
from sandbox_executor.git_paths import (
    empty_diff_summary as empty_diff_summary,
)
from sandbox_executor.git_paths import (
    is_generated_path as is_generated_path,
)
from sandbox_executor.git_paths import (
    is_metadata_path as is_metadata_path,
)
from sandbox_executor.git_paths import (
    parse_numstat as parse_numstat,
)
from sandbox_executor.git_repository import (
    INDEX_REFRESH_TIMEOUT_SECONDS as INDEX_REFRESH_TIMEOUT_SECONDS,
)
from sandbox_executor.git_repository import (
    GitCommandError as GitCommandError,
)
from sandbox_executor.git_repository import (
    GitRepository as GitRepository,
)
from sandbox_executor.git_repository import (
    GitRunnerCallable as GitRunnerCallable,
)
from sandbox_executor.git_repository import (
    run_git as run_git,
)
from sandbox_executor.redaction import redact_agent_secrets as redact_agent_secrets
from sandbox_executor.redaction import redact_command as redact_command

logger = logging.getLogger(__name__)

GitRunner = Callable[[list[str]], str]
_NAME_ONLY_ARGS: tuple[str, ...] = ("--name-only", "--no-renames", "-z")


def get_diff_numstat(repo_dir: str, base_ref: str, head_ref: str) -> list[tuple[int, int, str]]:
    res = GitRepository(repo_dir).diff("--numstat", base_ref, head_ref, "--", check=False)
    if res.returncode != 0:
        logger.debug(f"get_diff_numstat failed between {base_ref} and {head_ref}: {res.stderr}")
        return []
    return parse_numstat(res.stdout)


def resolve_ref(repo_dir: str, ref: str) -> str | None:
    if not ref or not ref.strip():
        return None

    clean_ref = ref.strip()
    # why: rev-parse --verify cannot take a '--' terminator, so leading option-like refs are refused here
    if clean_ref.startswith("-"):
        return None
    res = GitRepository(repo_dir).rev_parse(clean_ref, verify=True, check=False)
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return None


def branch_exists(repo_dir: str, branch_name: str, check_remote: bool = True) -> bool:
    clean_name = branch_name.strip()
    # why: refs/heads/ prefixes hide a leading dash from resolve_ref's guard, so refuse option-like names here too
    if not clean_name or clean_name.startswith("-"):
        return False

    if resolve_ref(repo_dir, f"refs/heads/{clean_name}") is not None:
        return True

    if resolve_ref(repo_dir, clean_name) is not None:
        return True

    if check_remote:
        remote_ref = f"origin/{clean_name}" if not clean_name.startswith("origin/") else clean_name
        if resolve_ref(repo_dir, f"refs/remotes/{remote_ref}") is not None:
            return True
        if resolve_ref(repo_dir, remote_ref) is not None:
            return True

    return False


def _nul_separated(repo_dir: str, args: list[str], git_runner: GitRunner | None) -> list[str]:
    output = GitRepository(repo_dir).run(args).stdout if git_runner is None else git_runner(args)
    return output.split("\0")


def changed_paths(
    repo_dir: str,
    base: str,
    head: str | None = None,
    exclude: tuple[str, ...] = EMPTY_DIFF_EXCLUDES,
    git_runner: GitRunner | None = None,
) -> list[str]:
    if head:
        net_changed = set(_nul_separated(repo_dir, ["diff", *_NAME_ONLY_ARGS, f"{base}...{head}", "--"], git_runner))
        own_log_args = ["log", "--first-parent", "--no-merges", *_NAME_ONLY_ARGS, "--format=", f"{base}..{head}", "--"]
        first_parent_own_paths = {entry.strip("\n") for entry in _nul_separated(repo_dir, own_log_args, git_runner)}
        raw = list(net_changed & first_parent_own_paths)
    else:
        working_tree_changed = _nul_separated(repo_dir, ["diff", *_NAME_ONLY_ARGS, base, "--"], git_runner)
        untracked_paths = _nul_separated(repo_dir, ["ls-files", "--others", "--exclude-standard", "-z"], git_runner)
        raw = working_tree_changed + untracked_paths
    return sorted({p for p in raw if p and not _is_excluded(p, exclude)})


def net_changed_paths(
    repo_dir: str,
    base: str,
    head: str,
    exclude: tuple[str, ...] = EMPTY_DIFF_EXCLUDES,
    git_runner: GitRunner | None = None,
) -> list[str]:
    raw = _nul_separated(repo_dir, ["diff", *_NAME_ONLY_ARGS, base, head, "--"], git_runner)
    return sorted({p for p in raw if p and not _is_excluded(p, exclude)})


def has_effective_diff(
    repo_dir: str,
    base: str,
    head: str | None = None,
    exclude: tuple[str, ...] = EMPTY_DIFF_EXCLUDES,
    git_runner: GitRunner | None = None,
) -> bool:
    return bool(changed_paths(repo_dir, base, head=head, exclude=exclude, git_runner=git_runner))
