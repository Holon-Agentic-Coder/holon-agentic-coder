from __future__ import annotations

import contextlib
import os
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

from sandbox_executor.failure_mode_leftovers import has_changes_besides_leftovers, is_failure_mode_leftover
from sandbox_executor.git_object_retry import is_unreadable_object_text
from sandbox_executor.module_budget_guard import (
    MODULE_BUDGET_CONFIG,
    module_budget_change_authorised,
    refusal_message,
)
from sandbox_executor.redaction import redact_agent_secrets

RunCmd = Callable[..., subprocess.CompletedProcess[str]]
_ERROR_CONTEXT_MAX_CHARS = 2000
_LEDGER_DIR_PREFIX = "holon-knowledge/ledger/"


class GitReadError(RuntimeError):
    pass


def is_ledger_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    return norm.startswith(_LEDGER_DIR_PREFIX) or norm == _LEDGER_DIR_PREFIX.rstrip("/")


def commits_since(repo_dir: str, base_sha: str | None, run_cmd: RunCmd) -> int:
    if not base_sha:
        return 0
    res = run_cmd(["git", "rev-list", "--count", f"{base_sha}..HEAD"], cwd=repo_dir, check=False)
    if res.returncode != 0:
        return -1
    raw = (res.stdout or "").strip()
    return int(raw) if raw.isdigit() else -1


def _restore_non_ledger_paths(
    repo_dir: str,
    tracked_in_head: Sequence[str],
    not_in_head: Sequence[str],
    run_cmd: RunCmd,
) -> str | None:
    if tracked_in_head:
        restore = run_cmd(
            ["git", "restore", "--source=HEAD", "--staged", "--worktree", "--", *tracked_in_head],
            cwd=repo_dir,
            check=False,
        )
        if restore.returncode != 0:
            return status_failure_detail(restore, "git restore failed")
    if not not_in_head:
        return None
    # why: without -f git refuses to unstage a new file that was edited again after it was staged.
    rm_cmd = ["git", "rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", *not_in_head]
    rm_res = run_cmd(rm_cmd, cwd=repo_dir, check=False)
    if rm_res.returncode != 0:
        return status_failure_detail(rm_res, "git rm failed")
    for rel_path in not_in_head:
        if is_failure_mode_leftover(rel_path):
            continue
        with contextlib.suppress(FileNotFoundError, IsADirectoryError):
            os.remove(os.path.join(repo_dir, rel_path))
    return None


def _partition_head_tracked_paths(
    repo_dir: str,
    paths: Sequence[str],
    run_cmd: RunCmd,
) -> tuple[list[str], list[str], str | None]:
    tree_res = run_cmd(["git", "ls-tree", "-r", "--name-only", "-z", "HEAD"], cwd=repo_dir, check=False)
    if tree_res.returncode != 0:
        return [], [], status_failure_detail(tree_res, "git ls-tree failed")
    head_tracked = {p for p in (tree_res.stdout or "").split("\0") if p}
    tracked_in_head = [p for p in paths if p in head_tracked]
    not_in_head = [p for p in paths if p not in head_tracked]
    return tracked_in_head, not_in_head, None


def discard_uncommitted_changes(
    repo_dir: str, reset_target: str, run_cmd: RunCmd, paths: Sequence[str] = ()
) -> str | None:
    if reset_target and reset_target != "HEAD":
        reset = run_cmd(["git", "reset", "--soft", reset_target], cwd=repo_dir, check=False)
        if reset.returncode != 0:
            return status_failure_detail(reset, "git reset failed")
    status_cmd = ["git", "status", "--porcelain", "-z", "--untracked-files=all", *(("--", *paths) if paths else ())]
    status_res = run_cmd(status_cmd, cwd=repo_dir, check=False)
    if status_res.returncode != 0:
        return status_failure_detail(status_res, "git status failed")
    non_ledger = [p for p in parse_porcelain_z_paths(status_res.stdout or "") if not is_ledger_path(p)]
    if not non_ledger:
        return None
    tracked_in_head, not_in_head, err = _partition_head_tracked_paths(repo_dir, non_ledger, run_cmd)
    if err is not None:
        return err
    return _restore_non_ledger_paths(repo_dir, tracked_in_head, not_in_head, run_cmd)


def status_failure_detail(result: subprocess.CompletedProcess[str], fallback: str) -> str:
    raw = (result.stderr or result.stdout or "").strip() or fallback
    detail = redact_agent_secrets(raw)
    if len(detail) > _ERROR_CONTEXT_MAX_CHARS:
        return detail[: _ERROR_CONTEXT_MAX_CHARS - 3] + "..."
    return detail


def read_git(repo_dir: str, args: Sequence[str], run_cmd: RunCmd) -> str:
    res = run_cmd(["git", *args], cwd=repo_dir, check=False)
    if res.returncode != 0:
        raise GitReadError(status_failure_detail(res, f"git {args[0]} failed"))
    return res.stdout or ""


def blobs_at(repo_dir: str, revision: str, run_cmd: RunCmd) -> dict[str, str]:
    listing = read_git(repo_dir, ["ls-tree", "-r", "-z", revision], run_cmd)
    entries = [entry.partition("\t") for entry in listing.split("\0") if entry]
    return {path: meta.split()[2] for meta, _tab, path in entries if meta.split()[1] == "blob"}


def check_worktree_has_changes(repo_dir: str, pathspec: Sequence[str], run_cmd: RunCmd) -> tuple[bool, str | None]:
    status_cmd = ["git", "status", "--porcelain", "--untracked-files=all", *pathspec]
    res = run_cmd(status_cmd, cwd=repo_dir, check=False)
    if res.returncode != 0:
        return False, f"Resolver status failed: {status_failure_detail(res, 'git status failed')}"
    return has_changes_besides_leftovers(res.stdout), None


def parse_porcelain_z_paths(raw: str) -> list[str]:
    if not raw:
        return []
    tokens = raw.split("\0")
    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        idx += 1
        if len(token) <= 3:
            continue
        status = token[:2]
        if status == "??" and is_failure_mode_leftover(token[3:]):
            continue
        paths.append(token[3:])
        if ("R" in status or "C" in status) and idx < len(tokens):
            if tokens[idx]:
                paths.append(tokens[idx])
            idx += 1
    return list(dict.fromkeys(paths))


def worktree_changed_paths_or_error(
    repo_dir: str, pathspec: Sequence[str], run_cmd: RunCmd
) -> tuple[list[str] | None, str | None]:
    cmd = ["git", "status", "--porcelain", "-z", "--untracked-files=all", *pathspec]
    status_proc = run_cmd(cmd, cwd=repo_dir, check=False)
    if status_proc.returncode != 0:
        return None, status_failure_detail(status_proc, "git status failed")
    return parse_porcelain_z_paths(status_proc.stdout or ""), None


def _restore_or_remove_budget_file(repo_dir: str, tracked_in_head: bool, run_cmd: RunCmd) -> str | None:
    if tracked_in_head:
        restore = ["git", "restore", "--source=HEAD", "--staged", "--worktree", "--", MODULE_BUDGET_CONFIG]
        res = run_cmd(restore, cwd=repo_dir, check=False)
        if res.returncode != 0:
            return f"Resolver budget restore failed: {status_failure_detail(res, 'git restore failed')}"
        return None
    rm_cmd = ["git", "rm", "-q", "--cached", "--ignore-unmatch", "--", MODULE_BUDGET_CONFIG]
    res = run_cmd(rm_cmd, cwd=repo_dir, check=False)
    if res.returncode != 0:
        return f"Resolver budget restore failed: {status_failure_detail(res, 'git rm failed')}"
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(repo_dir, MODULE_BUDGET_CONFIG))
    return None


def restore_budget_config_checked(
    repo_dir: str,
    intent_data: dict[str, Any],
    run_cmd: RunCmd,
    log_stderr: Callable[[str], None],
) -> str | None:
    if module_budget_change_authorised(intent_data):
        return None
    status = run_cmd(["git", "status", "--porcelain", "--", MODULE_BUDGET_CONFIG], cwd=repo_dir, check=False)
    if status.returncode != 0:
        return f"Resolver status failed: {status_failure_detail(status, 'git status failed')}"
    if not (status.stdout or "").strip():
        return None
    tracked = run_cmd(["git", "cat-file", "-e", f"HEAD:{MODULE_BUDGET_CONFIG}"], cwd=repo_dir, check=False)
    if tracked.returncode != 0 and is_unreadable_object_text(tracked.stderr or ""):
        return f"Resolver budget check failed: {status_failure_detail(tracked, 'git cat-file failed')}"
    restore_err = _restore_or_remove_budget_file(repo_dir, tracked.returncode == 0, run_cmd)
    if restore_err is not None:
        return restore_err
    refusal = refusal_message()
    log_stderr(f"Resolver: {refusal}")
    return refusal
