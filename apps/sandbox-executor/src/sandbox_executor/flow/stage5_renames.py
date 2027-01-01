from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.host_flow_records import _renames_between, _run_unforged_git, _scratch_repository
from sandbox_executor.flow.stage5_base import _merge_bases
from sandbox_executor.git import GitCommandError
from sandbox_executor.touch_set import TouchSet, out_of_set_files


@dataclass(frozen=True)
class _PathStep:
    renamed_to: dict[str, str]
    vacated: frozenset[str]


_MergeRenameEntries = list[tuple[list[tuple[str, str]], list[_PathStep]]]


def _resolve_commit(repo_dir: str, ref: str) -> str | None:
    resolved = _run_unforged_git(repo_dir, ["rev-parse", "--verify", f"{ref}^{{commit}}"], check=False)
    head_sha = resolved.stdout.strip()
    return head_sha if resolved.returncode == 0 and head_sha else None


def _own_commit_parents(repo_dir: str, head_sha: str, target_tip: str) -> dict[str, list[str]] | None:
    listed = _run_unforged_git(
        repo_dir,
        ["rev-list", "--topo-order", "--parents", head_sha, "--not", target_tip, "--"],
        check=False,
    )
    if listed.returncode != 0:
        return None
    own_parents: dict[str, list[str]] = {}
    for line in listed.stdout.splitlines():
        parts = line.split()
        if parts:
            own_parents[parts[0]] = parts[1:]
    return own_parents


def _target_merges(own_parents: dict[str, list[str]]) -> dict[str, tuple[str, str]]:
    merges: dict[str, tuple[str, str]] = {}
    for commit, parents in own_parents.items():
        if len(parents) != 2:
            continue
        in_flow = [parent for parent in parents if parent in own_parents]
        on_target = [parent for parent in parents if parent not in own_parents]
        if len(in_flow) == 1 and len(on_target) == 1:
            merges[commit] = (in_flow[0], on_target[0])
    return merges


def _flush_step(steps: list[_PathStep], renamed_to: dict[str, str], vacated: set[str]) -> None:
    if renamed_to or vacated:
        steps.append(_PathStep(dict(renamed_to), frozenset(vacated)))
        renamed_to.clear()
        vacated.clear()


def _parse_commit_steps(output: str) -> list[_PathStep]:
    tokens = output.split("\0")
    steps: list[_PathStep] = []
    renamed_to: dict[str, str] = {}
    vacated: set[str] = set()
    index = 0
    while index < len(tokens):
        status = tokens[index].lstrip("\n")
        if status == "\x1e":
            _flush_step(steps, renamed_to, vacated)
            index += 1
        elif status.startswith("R") and index + 2 < len(tokens):
            old, new = tokens[index + 1], tokens[index + 2]
            renamed_to[new] = old
            vacated.add(old)
            index += 3
        elif status in ("A", "D") and index + 1 < len(tokens):
            vacated.add(tokens[index + 1])
            index += 2
        else:
            index += 1
    _flush_step(steps, renamed_to, vacated)
    return steps


def _commit_steps_between(scratch: str, base: str, target_parent: str) -> list[_PathStep]:
    args = [
        "log",
        "--topo-order",
        "-m",
        "--first-parent",
        "--find-renames",
        "-l0",
        "--diff-filter=ADR",
        "--name-status",
        "-z",
        "--format=%x1e",
        f"{base}..{target_parent}",
        "--",
    ]
    logged = _run_unforged_git(scratch, args)
    return _parse_commit_steps(logged.stdout)


def _merge_target_renames(scratch: str, merges: dict[str, tuple[str, str]]) -> dict[str, _MergeRenameEntries]:
    renames_by_merge: dict[str, _MergeRenameEntries] = {}
    for commit, (flow_parent, target_parent) in merges.items():
        bases = _merge_bases(scratch, flow_parent, target_parent)
        renames_by_merge[commit] = [
            (_renames_between(scratch, base, target_parent), _commit_steps_between(scratch, base, target_parent))
            for base in bases
        ]
    return renames_by_merge


def _step_back(paths: set[str], step: _PathStep) -> set[str]:
    shifted: set[str] = set()
    for path in paths:
        if path in step.renamed_to:
            shifted.add(step.renamed_to[path])
        elif path not in step.vacated:
            shifted.add(path)
    return shifted


def _apply_merge_renames(active: set[str], entries: _MergeRenameEntries) -> set[str]:
    if not entries:
        return set(active)
    next_names: set[str] = set()
    for direct, commit_steps in entries:
        traced = set(active)
        for step in commit_steps:
            traced = _step_back(traced, step)
        next_names |= traced
        next_names.update(old for old, new in direct if new in active)
    return next_names


def _earlier_names_of(
    path: str,
    head_sha: str,
    own_parents: dict[str, list[str]],
    merges: dict[str, tuple[str, str]],
    renames_by_merge: dict[str, _MergeRenameEntries],
) -> set[str]:
    candidates: dict[str, set[str]] = {head_sha: {path}}
    collected: set[str] = set()
    for commit, parents in own_parents.items():
        active = candidates.get(commit)
        if not active:
            continue
        if commit in merges:
            flow_parent, _target_parent = merges[commit]
            shifted = _apply_merge_renames(active, renames_by_merge.get(commit, []))
            collected |= shifted
            candidates.setdefault(flow_parent, set()).update(shifted)
            continue
        for parent in parents:
            if parent in own_parents:
                candidates.setdefault(parent, set()).update(active)
    collected.discard(path)
    return collected


def _admitted_earlier_name(declared: TouchSet, earlier_names: set[str]) -> str | None:
    for candidate in sorted(earlier_names):
        if not out_of_set_files(declared, [candidate]):
            return candidate
    return None


def _read_target_merge_state(
    repo_dir: str, head_ref: str, target_tip: str
) -> tuple[str, dict[str, list[str]], dict[str, tuple[str, str]], dict[str, _MergeRenameEntries]] | None:
    head_sha = _resolve_commit(repo_dir, head_ref)
    if not head_sha:
        return None
    own_parents = _own_commit_parents(repo_dir, head_sha, target_tip)
    if not own_parents:
        return None
    merges = _target_merges(own_parents)
    if not merges:
        return None
    with _scratch_repository(repo_dir) as scratch:
        renames_by_merge = _merge_target_renames(scratch, merges)
    return head_sha, own_parents, merges, renames_by_merge


def without_target_renames(
    context: FlowContext,
    out_of_scope: Sequence[str],
    head_ref: str,
    target_tip: str,
    declared: TouchSet,
) -> list[str]:
    if not out_of_scope:
        return []
    try:
        state = _read_target_merge_state(context.target_worktree, head_ref, target_tip)
    except (GitCommandError, OSError):
        return list(out_of_scope)
    if state is None:
        return list(out_of_scope)
    head_sha, own_parents, merges, renames_by_merge = state
    admitted: dict[str, str] = {}
    for path in out_of_scope:
        earlier = _earlier_names_of(path, head_sha, own_parents, merges, renames_by_merge)
        if matched := _admitted_earlier_name(declared, earlier):
            admitted[path] = matched
    if admitted:
        details = ", ".join(f"{new} (was {old})" for new, old in admitted.items())
        context.log(f"Stage 5: admitted target-renamed path(s): {details}")
    return [path for path in out_of_scope if path not in admitted]
