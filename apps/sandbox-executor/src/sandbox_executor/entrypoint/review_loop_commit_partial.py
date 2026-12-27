from __future__ import annotations

import dataclasses
import os
from collections.abc import Sequence
from pathlib import Path

from sandbox_executor.entrypoint.review_loop_commit_status import (
    RunCmd,
    _partition_head_tracked_paths,
    commits_since,
    discard_uncommitted_changes,
    is_ledger_path,
    parse_porcelain_z_paths,
    status_failure_detail,
)
from sandbox_executor.entrypoint.review_loop_prompt import FindingDisposition
from sandbox_executor.touch_set import normalise_touch_path

PARTIAL_ISOLATION_REASON_PREFIX = "mixed applied and open"
# why: a renamed file that also holds a half edit can fall below the 50 percent that git uses by default.
# why: rename detection pairs a deleted file with one new file only, copy detection with every part of a split.
_MOVE_SIMILARITY = "--find-copies=30%"


def _shared_applied_open_paths(dispositions: Sequence[FindingDisposition]) -> tuple[str, ...]:
    applied = {
        normalise_touch_path(d.path) for d in dispositions if d.disposition == "applied" and d.path and d.path.strip()
    }
    opened = {
        normalise_touch_path(d.path) for d in dispositions if d.disposition == "open" and d.path and d.path.strip()
    }
    return tuple(sorted(applied & opened))


def _committed_paths_since(repo_dir: str, pre_resolver_head: str | None, run_cmd: RunCmd) -> set[str]:
    if not pre_resolver_head:
        return set()
    head_res = run_cmd(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=repo_dir, check=False)
    head = (head_res.stdout or "").strip()
    if head_res.returncode != 0 or not head or head == pre_resolver_head:
        return set()
    diff_res = run_cmd(
        ["git", "diff", "--name-only", "--no-renames", pre_resolver_head, head],
        cwd=repo_dir,
        check=False,
    )
    if diff_res.returncode != 0:
        return set()
    return {normalise_touch_path(line) for line in (diff_res.stdout or "").splitlines() if line.strip()}


def _has_uncommitted_edit(repo_dir: str, rel_path: str, run_cmd: RunCmd) -> bool:
    res = run_cmd(["git", "status", "--porcelain", "--", rel_path], cwd=repo_dir, check=False)
    return res.returncode == 0 and bool((res.stdout or "").strip())


def _register_untracked(repo_dir: str, paths: Sequence[str], run_cmd: RunCmd) -> str | None:
    untracked_cmd = ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", *paths]
    untracked_res = run_cmd(untracked_cmd, cwd=repo_dir, check=False)
    if untracked_res.returncode != 0:
        return status_failure_detail(untracked_res, "git ls-files failed")
    untracked = [path for path in (untracked_res.stdout or "").split("\0") if path]
    if not untracked:
        return None
    # why: git pairs a deleted file only with a new file that the index knows.
    add_res = run_cmd(["git", "add", "--intent-to-add", "--", *untracked], cwd=repo_dir, check=False)
    return status_failure_detail(add_res, "git add failed") if add_res.returncode != 0 else None


def _non_blank_lines(text: str) -> set[str]:
    return {line.strip() for line in text.splitlines()} - {""}


def _worktree_lines(repo_dir: str, rel_paths: Sequence[str]) -> set[str]:
    files = [path for path in (Path(repo_dir, rel) for rel in rel_paths) if path.is_file() and not path.is_symlink()]
    return {line for path in files for line in _non_blank_lines(path.read_text(encoding="utf-8", errors="replace"))}


def _head_lines(repo_dir: str, rel_path: str, run_cmd: RunCmd) -> set[str]:
    try:
        blob_res = run_cmd(["git", "cat-file", "blob", f"HEAD:{rel_path}"], cwd=repo_dir, check=False)
    # why: without readable lines the move cannot be proven safe, so the caller refuses it.
    except UnicodeDecodeError:
        return set()
    return _non_blank_lines(blob_res.stdout or "") if blob_res.returncode == 0 else set()


def _targets_holding_moved_content(
    repo_dir: str, source: str, new_shared: Sequence[str], kept_lines: set[str], run_cmd: RunCmd
) -> tuple[list[str], str | None]:
    diff_cmd = ["git", "diff", "--name-status", "-z", _MOVE_SIMILARITY, "--diff-filter=RC", "HEAD"]
    diff_res = run_cmd([*diff_cmd, "--", source, *new_shared], cwd=repo_dir, check=False)
    if diff_res.returncode != 0:
        return [], status_failure_detail(diff_res, "git diff failed")
    targets = (diff_res.stdout or "").split("\0")[2::3]
    if not targets:
        return [], None
    source_lines = _head_lines(repo_dir, source, run_cmd)
    moved_lines = {target: source_lines & _worktree_lines(repo_dir, [target]) for target in targets}
    return [target for target, moved in moved_lines.items() if not moved or moved - kept_lines], None


def _uncommitted_paths(
    repo_dir: str, shared: Sequence[str], run_cmd: RunCmd
) -> tuple[list[str], list[str], str | None]:
    register_err = _register_untracked(repo_dir, shared, run_cmd)
    if register_err is not None:
        return [], [], register_err
    status_cmd = ["git", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"]
    status_res = run_cmd(status_cmd, cwd=repo_dir, check=False)
    if status_res.returncode != 0:
        return [], [], status_failure_detail(status_res, "git status failed")
    # why: a ledger file never enters the commit, neither as a deletion nor as the place that keeps moved content.
    changed = [path for path in parse_porcelain_z_paths(status_res.stdout or "") if not is_ledger_path(path)]
    return _partition_head_tracked_paths(repo_dir, changed, run_cmd)


def _shared_rename_error(repo_dir: str, shared: Sequence[str], run_cmd: RunCmd) -> str | None:
    in_head, added, paths_err = _uncommitted_paths(repo_dir, shared, run_cmd)
    if paths_err is not None:
        return paths_err
    new_shared = [path for path in added if path in shared]
    if not new_shared:
        return None
    # why: a shared source is restored by the clean-up.
    unshared_in_head = [path for path in in_head if path not in shared]
    unshared_added = [path for path in added if path not in shared]
    kept_lines = _worktree_lines(repo_dir, [*unshared_in_head, *unshared_added])
    moves: list[str] = []
    for source in unshared_in_head:
        if os.path.lexists(os.path.join(repo_dir, source)):
            continue
        targets, diff_err = _targets_holding_moved_content(repo_dir, source, new_shared, kept_lines, run_cmd)
        if diff_err is not None:
            return diff_err
        moves.extend(f"{source} -> {target}" for target in targets)
    if not moves:
        return None
    # why: removing a new file that holds moved content would commit the deletion of the old file and lose it.
    return f"shared file(s) created by a rename: {', '.join(moves)}"


def _downgrade_paths(
    dispositions: tuple[FindingDisposition, ...],
    blocked_paths: set[str],
    reason: str,
) -> tuple[FindingDisposition, ...]:
    return tuple(
        dataclasses.replace(d, disposition="open", commit_sha=None, evidence=reason)
        if d.disposition == "applied" and normalise_touch_path(d.path) in blocked_paths
        else d
        for d in dispositions
    )


def _downgrade_single_file_mixed(
    dispositions: tuple[FindingDisposition, ...],
    reason: str,
) -> tuple[FindingDisposition, ...]:
    updated: list[FindingDisposition] = []
    for item in dispositions:
        if item.disposition == "applied":
            updated.append(dataclasses.replace(item, disposition="open", commit_sha=None, evidence=reason))
        elif item.disposition == "open":
            evidence = f"{item.evidence}; {reason}" if item.evidence else reason
            updated.append(dataclasses.replace(item, commit_sha=None, evidence=evidence))
        else:
            updated.append(item)
    return tuple(updated)


def _isolate_single_file_mixed(
    repo_dir: str,
    pre_resolver_head: str | None,
    dispositions: tuple[FindingDisposition, ...],
    single_path: str,
    run_cmd: RunCmd,
) -> tuple[tuple[FindingDisposition, ...], bool, str | None]:
    count = commits_since(repo_dir, pre_resolver_head, run_cmd)
    if count == 1:
        err = discard_uncommitted_changes(repo_dir, "HEAD", run_cmd)
        if err is not None:
            return dispositions, False, f"Resolver partial-edit isolation failed: {err}"
        return dispositions, True, None
    count_label = f"{count} commits" if count >= 0 else "unknown commit count"
    reason = f"{PARTIAL_ISOLATION_REASON_PREFIX} findings on {single_path} ({count_label} since base)"
    updated = _downgrade_single_file_mixed(dispositions, reason)
    err = discard_uncommitted_changes(repo_dir, pre_resolver_head or "HEAD", run_cmd)
    if err is not None:
        return updated, False, f"Resolver partial-edit isolation failed: {err}"
    return updated, False, None


def _isolate_multi_file_shared(
    repo_dir: str,
    pre_resolver_head: str | None,
    dispositions: tuple[FindingDisposition, ...],
    run_cmd: RunCmd,
) -> tuple[tuple[FindingDisposition, ...], bool, str | None]:
    shared = [path for path in _shared_applied_open_paths(dispositions) if not is_ledger_path(path)]
    if not shared:
        return dispositions, True, None
    committed = _committed_paths_since(repo_dir, pre_resolver_head, run_cmd)
    inseparable = [path for path in shared if path not in committed and _has_uncommitted_edit(repo_dir, path, run_cmd)]
    updated = dispositions
    if inseparable:
        reason = f"{PARTIAL_ISOLATION_REASON_PREFIX} edits on shared file(s): {', '.join(inseparable)}"
        updated = _downgrade_paths(dispositions, set(inseparable), reason)
    err = _shared_rename_error(repo_dir, shared, run_cmd)
    if err is None:
        err = discard_uncommitted_changes(repo_dir, "HEAD", run_cmd, paths=shared)
    if err is not None:
        return updated, False, f"Resolver partial-edit isolation failed: {err}"
    return updated, any(d.disposition == "applied" for d in updated), None


def isolate_partial_file_edits(
    repo_dir: str,
    pre_resolver_head: str | None,
    dispositions: tuple[FindingDisposition, ...],
    run_cmd: RunCmd,
) -> tuple[tuple[FindingDisposition, ...], bool, str | None]:
    has_applied = any(d.disposition == "applied" for d in dispositions)
    has_open = any(d.disposition == "open" for d in dispositions)
    if not (has_applied and has_open):
        return dispositions, True, None
    normalised_paths = [normalise_touch_path(d.path) if d.path and d.path.strip() else "" for d in dispositions]
    if all(normalised_paths):
        distinct_paths = tuple(sorted(set(normalised_paths)))
        if len(distinct_paths) == 1:
            return _isolate_single_file_mixed(repo_dir, pre_resolver_head, dispositions, distinct_paths[0], run_cmd)
    return _isolate_multi_file_shared(repo_dir, pre_resolver_head, dispositions, run_cmd)
