from __future__ import annotations

import dataclasses
from collections.abc import Sequence

from sandbox_executor.entrypoint.review_loop_commit_status import RunCmd, commits_since, discard_uncommitted_changes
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
    shared = _shared_applied_open_paths(dispositions)
    if not shared:
        return dispositions, True, None
    reason = f"{PARTIAL_ISOLATION_REASON_PREFIX} findings on shared file(s): {', '.join(shared)}"
    held_back = tuple(
        dataclasses.replace(d, disposition="open", commit_sha=None, evidence=reason)
        if d.disposition == "applied"
        else d
        for d in dispositions
    )
    err = discard_uncommitted_changes(repo_dir, pre_resolver_head or "HEAD", run_cmd)
    if err is not None:
        return held_back, False, f"Resolver partial-edit isolation failed: {err}"
    return held_back, False, None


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
