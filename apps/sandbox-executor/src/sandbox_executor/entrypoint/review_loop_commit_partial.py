from __future__ import annotations

import dataclasses
from collections.abc import Sequence

from sandbox_executor.entrypoint.review_loop_commit_status import RunCmd, status_failure_detail
from sandbox_executor.entrypoint.review_loop_prompt import FindingDisposition
from sandbox_executor.touch_set import normalise_touch_path


def _shared_applied_open_paths(dispositions: Sequence[FindingDisposition]) -> tuple[str, ...]:
    applied = {normalise_touch_path(d.path) for d in dispositions if d.disposition == "applied" and d.path}
    opened = {normalise_touch_path(d.path) for d in dispositions if d.disposition == "open" and d.path}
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


def isolate_partial_file_edits(
    repo_dir: str,
    pre_resolver_head: str | None,
    dispositions: tuple[FindingDisposition, ...],
    run_cmd: RunCmd,
) -> tuple[tuple[FindingDisposition, ...], bool, str | None]:
    shared = _shared_applied_open_paths(dispositions)
    if not shared:
        return dispositions, True, None
    committed = _committed_paths_since(repo_dir, pre_resolver_head, run_cmd)
    separable = [path for path in shared if path in committed]
    inseparable = [path for path in shared if path not in committed and _has_uncommitted_edit(repo_dir, path, run_cmd)]
    if separable:
        restore = run_cmd(["git", "checkout", "HEAD", "--", *separable], cwd=repo_dir, check=False)
        if restore.returncode != 0:
            detail = status_failure_detail(restore, "git checkout failed")
            return dispositions, False, f"Resolver partial-edit isolation failed: {detail}"
    if not inseparable:
        return dispositions, True, None
    reason = f"mixed applied and open edits on shared file(s): {', '.join(inseparable)}"
    updated = _downgrade_paths(dispositions, set(inseparable), reason)
    restore = run_cmd(["git", "checkout", "HEAD", "--", *inseparable], cwd=repo_dir, check=False)
    if restore.returncode != 0:
        detail = status_failure_detail(restore, "git checkout failed")
        return updated, False, f"Resolver partial-edit isolation failed: {detail}"
    if not any(d.disposition == "applied" for d in updated):
        return updated, False, None
    return updated, True, None
