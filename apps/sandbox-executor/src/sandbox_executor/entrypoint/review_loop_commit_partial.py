from __future__ import annotations

import dataclasses
from collections.abc import Sequence

from sandbox_executor.entrypoint.review_loop_commit_status import (
    RunCmd,
    commits_since,
    discard_uncommitted_changes,
    is_ledger_path,
    status_failure_detail,
)
from sandbox_executor.entrypoint.review_loop_prompt import FindingDisposition
from sandbox_executor.touch_set import normalise_touch_path

PARTIAL_ISOLATION_REASON_PREFIX = "mixed applied and open"
# why: a renamed file that also holds a half edit can fall below the 50 percent that git uses by default.
_RENAME_SIMILARITY = "--find-renames=30%"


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


def _shared_rename_error(repo_dir: str, shared: Sequence[str], run_cmd: RunCmd) -> str | None:
    untracked_cmd = ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", *shared]
    untracked_res = run_cmd(untracked_cmd, cwd=repo_dir, check=False)
    if untracked_res.returncode != 0:
        return status_failure_detail(untracked_res, "git ls-files failed")
    untracked = [path for path in (untracked_res.stdout or "").split("\0") if path]
    if untracked:
        # why: git pairs a deleted file only with a new file that the index knows.
        add_res = run_cmd(["git", "add", "--intent-to-add", "--", *untracked], cwd=repo_dir, check=False)
        if add_res.returncode != 0:
            return status_failure_detail(add_res, "git add failed")
    diff_cmd = ["git", "diff", "--name-status", "-z", _RENAME_SIMILARITY, "--diff-filter=RC", "HEAD"]
    diff_res = run_cmd(diff_cmd, cwd=repo_dir, check=False)
    if diff_res.returncode != 0:
        return status_failure_detail(diff_res, "git diff failed")
    tokens = (diff_res.stdout or "").split("\0")
    # why: a shared source is restored by the clean-up and a ledger source never enters the commit.
    renames = [
        f"{source} -> {target}"
        for source, target in zip(tokens[1::3], tokens[2::3], strict=False)
        if target in shared and source not in shared and not is_ledger_path(source)
    ]
    if not renames:
        return None
    # why: removing a renamed file without its old path would commit the deletion of the old file.
    return f"shared file(s) created by a rename: {', '.join(renames)}"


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
