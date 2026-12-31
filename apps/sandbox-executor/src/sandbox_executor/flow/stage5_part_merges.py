from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.host_flow_records import (
    _HostRecord,
    _merge_records_of,
    _RecordKind,
    _restore_cut_history,
    _run_unforged_git,
    _scratch_repository,
    _stored_parents,
)
from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.stage5_resolver_edits import (
    _earlier_names,
    _merge_bases,
    _names_at_commits,
    _paths_changed_by,
)
from sandbox_executor.git import net_changed_paths
from sandbox_executor.plan_paths import bare_branch, split_plan_branch

_PART_MERGES = _RecordKind(
    "flow-part-merges",
    "the record of the merged parts of plan branch",
    "plan_branch",
    "merge_commits",
)


def _part_merge_record(worktree: str, plan_branch: str) -> _HostRecord:
    plan = bare_branch(plan_branch)
    key = f"{os.path.realpath(worktree)}\0{plan}"
    return _HostRecord(worktree, _PART_MERGES, plan, hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")


@dataclass(frozen=True)
class _TargetOps:
    read_target: Callable[[FlowContext, str], Any]
    held_by_target: Callable[[str, Any, list[str], str], set[str]]
    recorded_target: Callable[[FlowContext, str | None], str | None]
    comparison_of_target: type[Any]


@dataclass(frozen=True)
class _PartMergeLineage:
    root_target: str
    recorded_part_merges: frozenset[str]


@dataclass(frozen=True)
class _WalkInputs:
    differing: list[str]
    all_parents: dict[str, list[str]]
    walk_parents: dict[str, list[str]]
    recorded_part_merges: frozenset[str]
    recorded_resolutions: dict[str, set[str]]


def _resolve_part_merge_lineage(context: FlowContext, plan_branch: str, ops: _TargetOps) -> _PartMergeLineage | None:
    repo_dir = context.target_worktree
    has_mark = False
    recorded_merges: set[str] = set()
    seen: set[str] = set()
    root_target: str | None = None
    current: str | None = plan_branch
    is_initial = True
    while current is not None:
        bare = bare_branch(current)
        if bare in seen:
            break
        seen.add(bare)
        merges = _part_merge_record(repo_dir, current).read()
        if merges is not None:
            has_mark = True
            recorded_merges.update(merges)
        lookup_context = context if is_initial else FlowContext(target_worktree=repo_dir)
        is_initial = False
        next_target = ops.recorded_target(lookup_context, current)
        if next_target is None:
            break
        root_target = next_target
        if not split_plan_branch(next_target)[1]:
            break
        current = next_target
    if not has_mark or root_target is None:
        return None
    return _PartMergeLineage(root_target, frozenset(recorded_merges))


def _common_target_commits(repo_dir: str, head_ref: str, target_tip: str, target_branch: str) -> list[str]:
    bases = _merge_bases(repo_dir, head_ref, target_tip)
    if not bases:
        detail = f"{head_ref} has no common commit with '{target_branch}', so its changed files cannot be told"
        raise HostRemoteError("comparison", target_branch, "origin", detail)
    return bases


def _differing_paths(
    repo_dir: str, head_ref: str, target_tip: str, merge_bases: list[str], ops: _TargetOps
) -> list[str]:
    differing = sorted(
        {
            path
            for base in merge_bases
            for path in net_changed_paths(
                repo_dir, base, head_ref, git_runner=lambda args: _run_unforged_git(repo_dir, args).stdout
            )
        }
    )
    if not differing:
        return []
    comparison = ops.comparison_of_target(None, merge_bases, target_tip)
    held = ops.held_by_target(repo_dir, comparison, differing, head_ref)
    return [path for path in differing if path not in held]


def _reachable_walk_parents(
    head: str,
    own_order: list[str],
    all_parents: dict[str, list[str]],
    recorded_part_merges: frozenset[str],
) -> dict[str, list[str]]:
    own_set = set(own_order)
    visited: set[str] = set()
    stack = [head] if head in own_set else []
    while stack:
        commit = stack.pop()
        if commit in visited or commit not in own_set:
            continue
        visited.add(commit)
        parents = all_parents[commit]
        if commit in recorded_part_merges:
            # why: follow a recorded part merge to its first parent only so merged part changes are admitted
            if parents and parents[0] in own_set:
                stack.append(parents[0])
            continue
        for parent in reversed(parents):
            if parent in own_set:
                stack.append(parent)
    walk_parents: dict[str, list[str]] = {}
    for commit in own_order:
        if commit not in visited:
            continue
        parents = all_parents[commit]
        walk_parents[commit] = parents[:1] if commit in recorded_part_merges else parents
    return walk_parents


def _unadmitted_paths(scratch: str, inputs: _WalkInputs) -> list[str]:
    earlier = {commit: _earlier_names(scratch, inputs.all_parents[commit]) for commit in inputs.walk_parents}
    names = {path: _names_at_commits(path, inputs.walk_parents, earlier) for path in inputs.differing}
    attributed: set[str] = set()
    for commit in inputs.walk_parents:
        if commit in inputs.recorded_part_merges:
            continue
        remaining = [path for path in inputs.differing if path not in attributed]
        if not remaining:
            break
        resolved = inputs.recorded_resolutions.get(commit, set())
        unexplained = sorted(set().union(*(names[path][commit] for path in remaining)) - resolved)
        if not unexplained:
            continue
        changed_names = _paths_changed_by(scratch, commit, inputs.all_parents, unexplained)
        attributed |= {path for path in remaining if names[path][commit] & changed_names}
    return sorted(attributed)


def _without_recorded_part_merges(
    context: FlowContext, plan_branch: str | None, head_ref: str, ops: _TargetOps
) -> list[str] | None:
    if not plan_branch:
        return None
    lineage = _resolve_part_merge_lineage(context, plan_branch, ops)
    if lineage is None:
        return None
    repo_dir = context.target_worktree
    target_tip = ops.read_target(context, lineage.root_target).tip
    if not target_tip:
        detail = f"origin has no target branch '{lineage.root_target}' to compare with"
        raise HostRemoteError("comparison", lineage.root_target, "origin", detail)
    _restore_cut_history(repo_dir, lineage.root_target, [head_ref, target_tip])
    merge_bases = _common_target_commits(repo_dir, head_ref, target_tip, lineage.root_target)
    differing = _differing_paths(repo_dir, head_ref, target_tip, merge_bases, ops)
    if not differing:
        return []
    head = _run_unforged_git(repo_dir, ["rev-parse", "--verify", f"{head_ref}^{{commit}}"]).stdout.strip()
    own_commits = _merge_records_of(repo_dir, ["--topo-order", head, "--not", target_tip])
    recorded_resolutions = {commit: set(record.read() or ()) for commit, record in own_commits.items()}
    with _scratch_repository(repo_dir) as scratch:
        all_parents = {commit: _stored_parents(scratch, commit) for commit in own_commits}
        walk_parents = _reachable_walk_parents(head, list(own_commits), all_parents, lineage.recorded_part_merges)
        inputs = _WalkInputs(
            differing=differing,
            all_parents=all_parents,
            walk_parents=walk_parents,
            recorded_part_merges=lineage.recorded_part_merges,
            recorded_resolutions=recorded_resolutions,
        )
        kept = _unadmitted_paths(scratch, inputs)
    if admitted := [path for path in differing if path not in kept]:
        context.log(
            f"Stage 5: not a change of this pull request, brought in by recorded host merges: {', '.join(admitted)}"
        )
    return kept
