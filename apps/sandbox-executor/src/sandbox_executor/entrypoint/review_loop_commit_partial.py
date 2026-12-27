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


def _possible_rename_error(repo_dir: str, shared: Sequence[str], run_cmd: RunCmd) -> str | None:
    cmd = ["git", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"]
    res = run_cmd(cmd, cwd=repo_dir, check=False)
    if res.returncode != 0:
        return status_failure_detail(res, "git status failed")
    entries = [(token[:2], token[3:]) for token in (res.stdout or "").split("\0") if len(token) > 3]
    deleted = {path for status, path in entries if "D" in status and "A" not in status and not is_ledger_path(path)}
    added = {path for status, path in entries if status == "??" or "A" in status}
    new_shared = sorted((added & set(shared)) - deleted)
    if not new_shared or not deleted:
        return None
    # why: removing a renamed file without its old path would commit the deletion of the old file.
    return f"new shared file(s) {', '.join(new_shared)} may be a rename of deleted file(s) {', '.join(sorted(deleted))}"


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
    err = _possible_rename_error(repo_dir, shared, run_cmd)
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
