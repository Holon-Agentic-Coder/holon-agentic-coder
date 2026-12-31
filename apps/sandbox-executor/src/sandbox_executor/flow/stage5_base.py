from __future__ import annotations

from dataclasses import dataclass, field

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import _execution_parent_plan_branch, _resolve_branch_ref
from sandbox_executor.flow.host_flow_records import (
    _common_base,
    _HostRecordError,
    _merge_records_of,
    _renames_between,
    _restore_cut_history,
    _run_unforged_git,
    _scratch_repository,
    _split_record,
)
from sandbox_executor.flow.host_remote import HostRemoteError, _origin_branch_tip
from sandbox_executor.flow.stage5_part_merges import _TargetOps, _without_recorded_part_merges
from sandbox_executor.flow.stage5_resolver_edits import (
    _differing_from_automatic_merge,
    _merge_bases,
    _recorded_resolver_edits,
    _tree_entries,
)
from sandbox_executor.git import run_git
from sandbox_executor.plan_paths import bare_branch, is_child_plan_branch, split_plan_branch
from sandbox_executor.ref_names import lineage_root


def _fetch_missing_commit(repo_dir: str, branch: str, commit: str) -> None:
    present = ["cat-file", "-e", f"{commit}^{{commit}}"]
    if run_git(present, cwd=repo_dir, check=False).returncode == 0:
        return
    fetched = run_git(["fetch", "--no-tags", "--", "origin", commit], cwd=repo_dir, check=False, timeout=300)
    if fetched.returncode != 0 or run_git(present, cwd=repo_dir, check=False).returncode != 0:
        detail = (
            f"commit {commit} of '{branch}' cannot be fetched, so the changed files were not compared with it; "
            f"resume from calibrate once origin serves it: {(fetched.stderr or '').strip()}"
        )
        raise HostRemoteError("fetch", branch, "origin", detail)


@dataclass(frozen=True)
class _OriginRead:
    tip: str | None = None
    failed: bool = False


@dataclass(frozen=True)
class _Comparison:
    plan_base: str | None = None
    merge_bases: list[str] = field(default_factory=list)
    own_commits_after: str | None = None


def _named_target(context: FlowContext) -> str:
    named = (context.intent_data or {}).get("target_branch")
    return str(named or "main")


def _read_target(context: FlowContext, target_branch: str) -> _OriginRead:
    repo_dir = context.target_worktree
    try:
        # why: local and remote-tracking refs are agent-writable, so the target is the tip origin itself reports
        tip = _origin_branch_tip(repo_dir, target_branch, context.log)
    except HostRemoteError as exc:
        context.log(f"The target branch '{target_branch}' cannot be read on origin: {exc}")
        return _OriginRead(failed=True)
    if not tip:
        context.log(f"Origin has no target branch '{target_branch}'")
        return _OriginRead()
    _fetch_missing_commit(repo_dir, target_branch, tip)
    return _OriginRead(tip)


def _target_tip(context: FlowContext) -> str | None:
    target = _read_target(context, _named_target(context))
    return target.tip


def _read_plan(context: FlowContext, plan_branch: str) -> _OriginRead:
    repo_dir = context.target_worktree
    try:
        # why: an agent can move the local plan branch past its own change, which would leave an empty diff
        tip = _origin_branch_tip(repo_dir, plan_branch, context.log)
    except HostRemoteError as exc:
        context.log(f"Stage 5: the plan branch '{plan_branch}' is no base, it cannot be read on origin: {exc}")
        return _OriginRead(failed=True)
    if not tip:
        context.log(f"Stage 5: the plan branch '{plan_branch}' is no base, origin does not have it")
        return _OriginRead()
    _fetch_missing_commit(repo_dir, plan_branch, tip)
    return _OriginRead(tip)


def _common_commits(repo_dir: str, head_ref: str, other: str, branch: str) -> list[str]:
    bases = _merge_bases(repo_dir, head_ref, other)
    if not bases:
        detail = f"{head_ref} has no common commit with '{branch}', so its changed files cannot be told"
        raise HostRemoteError("comparison", branch, "origin", detail)
    return bases


def _intent_of(plan_branch: str) -> str:
    return bare_branch(plan_branch) if is_child_plan_branch(plan_branch) else split_plan_branch(plan_branch)[0]


def _intent_names(context: FlowContext, plan_branch: str | None) -> dict[str, str]:
    if context.intent_data or not plan_branch:
        return context.intent_data or {}
    # why: a calibration on its own knows only its branches, and Stage 1 takes the slug of a new flow from the branch
    intent = _intent_of(plan_branch)
    if lineage_root(intent) != intent:
        return {"branch": intent, "parent_intent_id": lineage_root(intent)}
    return {"branch": intent, "slug": intent.split("-", 2)[-1]}


def _recorded_target(context: FlowContext, plan_branch: str | None) -> str | None:
    # why: container entry points load this module, and the start record would bring the whole stage package with it
    from sandbox_executor.flow.stages.flow_start_record import (
        _FlowStartRecordError,
        _new_start_key,
        _recorded_flow_start,
    )

    names = {"target_worktree": context.target_worktree, "intent_data": context.intent_data or {}}
    named_key = _new_start_key(context.target_worktree, _intent_names(context, plan_branch))
    checkpoint = context.checkpoint_path or named_key
    try:
        start = _recorded_flow_start(checkpoint, {"context": names})
    except _FlowStartRecordError as exc:
        flow = f"plan branch '{bare_branch(plan_branch)}'" if plan_branch else "this flow"
        raise _HostRecordError(f"the record of the flow start of {flow} cannot be read: {exc.cause}") from exc
    return start.target_branch if start is not None and start.splits_recorded else None


def _is_recorded_split_or_part(repo_dir: str, plan_branch: str, target_branch: str) -> bool:
    if _split_record(repo_dir, plan_branch).read() is not None:
        return True
    parts = _split_record(repo_dir, target_branch).read() or ()
    return _intent_of(plan_branch) in {bare_branch(part) for part in parts}


def _local_comparison(
    context: FlowContext, plan_branch: str | None, head_ref: str, target_branch: str, merge_bases: list[str]
) -> _Comparison:
    repo_dir = context.target_worktree
    base = _resolve_branch_ref(repo_dir, plan_branch, prefer_remote=False) if plan_branch else None
    if not base:
        # why: an agent can delete the local plan branch and move the local target branch past its own change
        base = merge_bases[0] if merge_bases else _resolve_branch_ref(repo_dir, target_branch, prefer_remote=False)
    if base:
        _common_commits(repo_dir, head_ref, base, plan_branch or target_branch)
    return _Comparison(base, merge_bases)


def _comparison_without_target(
    context: FlowContext, plan_branch: str | None, head_ref: str, target_branch: str, reads: list[_OriginRead]
) -> _Comparison:
    if all(read.failed for read in reads):
        context.log("Stage 5: origin cannot be read at all, so the local plan branch is the base")
        return _local_comparison(context, plan_branch, head_ref, target_branch, [])
    published = next((read.tip for read in reads if read.tip), None)
    if not published or not plan_branch:
        detail = "origin gives neither a target branch nor a plan branch that the changed files can be compared with"
        raise HostRemoteError("comparison", plan_branch or target_branch, "origin", detail)
    context.log("Stage 5: the changed files are not compared with the target branch, but with origin's plan branch")
    return _Comparison(merge_bases=_common_commits(context.target_worktree, head_ref, published, plan_branch))


def _restore_compared_history(repo_dir: str, branch: str, head_ref: str, reads: list[_OriginRead]) -> None:
    if published := [read.tip for read in reads if read.tip]:
        _restore_cut_history(repo_dir, branch, [head_ref, *published])


def _comparison_by_records(
    context: FlowContext, plan_branch: str | None, head_ref: str, target_branch: str
) -> _Comparison:
    repo_dir = context.target_worktree
    has_parts = plan_branch is not None and _is_recorded_split_or_part(repo_dir, plan_branch, target_branch)
    target = _read_target(context, target_branch)
    plan = _read_plan(context, plan_branch) if plan_branch and (has_parts or not target.tip) else None
    reads = [target, plan] if plan else [target]
    _restore_compared_history(repo_dir, plan_branch or target_branch, head_ref, reads)
    if plan_branch and has_parts and plan and plan.tip:
        _common_commits(repo_dir, head_ref, plan.tip, plan_branch)
        merge_bases = _merge_bases(repo_dir, head_ref, target.tip) if target.tip else []
        return _Comparison(plan.tip, merge_bases, target.tip)
    if target.tip:
        merge_bases = _common_commits(repo_dir, head_ref, target.tip, target_branch)
        return _Comparison(None, merge_bases, target.tip)
    return _comparison_without_target(context, plan_branch, head_ref, target_branch, reads)


def _comparison_of(context: FlowContext, plan_branch: str | None, head_ref: str) -> _Comparison:
    recorded_target = _recorded_target(context, plan_branch)
    if recorded_target is not None:
        return _comparison_by_records(context, plan_branch, head_ref, recorded_target)
    tip = _target_tip(context)
    merge_bases = _merge_bases(context.target_worktree, head_ref, tip) if tip else []
    return _local_comparison(context, plan_branch, head_ref, _named_target(context), merge_bases)


def _changed_by_merging(scratch: str, tip: str, head: str, name_at_tip: dict[str, str]) -> set[str]:
    # why: the common base holds markers or one side of a conflict, so only the merge of tip and head tells the change
    names = sorted({*name_at_tip, *name_at_tip.values()})
    differing = _differing_from_automatic_merge(scratch, tip, [tip, head], names)
    return {old for old, new in name_at_tip.items() if {old, new} & differing}


def _changed_by_the_flow(scratch: str, tip: str, head: str, merge_bases: list[str], paths: list[str]) -> set[str]:
    # why: git merges several merge bases into one, and only that one tells a change of the flow from one of the target
    joined = _common_base(scratch, merge_bases)
    if joined is None:
        return set(paths)
    common, conflicted = joined
    unsettled = conflicted & set(paths)
    at_common, at_tip, at_head = [_tree_entries(scratch, ref, paths) for ref in (common, tip, head)]
    changed = {path for path in paths if path not in unsettled and at_head.get(path) != at_common.get(path)}
    gone = changed - at_tip.keys() - at_head.keys()
    if not gone and not unsettled:
        return changed
    renamed = {old: new for old, new in _renames_between(scratch, common, tip) if old in gone | unsettled}
    new_at_head = _tree_entries(scratch, head, sorted(renamed.values()))
    # why: a file gone on both sides is no change, unless the flow deleted what the target branch only renamed
    changed -= {path for path in gone if path not in renamed or renamed[path] in new_at_head}
    return changed | _changed_by_merging(scratch, tip, head, {path: renamed.get(path, path) for path in unsettled})


def _held_by_target_branch(repo_dir: str, comparison: _Comparison, paths: list[str], head_ref: str) -> set[str]:
    tip = comparison.own_commits_after
    # why: a merge base older than another one names what only the target branch changed between the two
    if not paths or not tip or len(comparison.merge_bases) < 2:
        return set()
    target_line = _run_unforged_git(repo_dir, ["rev-list", "--first-parent", tip, "--"]).stdout.split()
    older = set(comparison.merge_bases) & set(target_line)
    at_head = _tree_entries(repo_dir, head_ref, paths)
    at_tip, *at_older = [_tree_entries(repo_dir, ref, paths) for ref in (tip, *older)]
    held = {path for path, entry in at_head.items() if at_tip.get(path) == entry}
    taken = {path for path in paths if any(at_head.get(path) == entries.get(path) for entries in (at_tip, *at_older))}
    if not taken - held:
        return held
    head = _run_unforged_git(repo_dir, ["rev-parse", "--verify", f"{head_ref}^{{commit}}"]).stdout.strip()
    with _scratch_repository(repo_dir) as scratch:
        # why: a flow that takes back its own merged change also holds an older entry
        return taken - _changed_by_the_flow(scratch, tip, head, comparison.merge_bases, sorted(taken - held))


def _read_target_tip(context: FlowContext, target_branch: str) -> str | None:
    return _read_target(context, target_branch).tip


def _held_by_target_for_tip(
    repo_dir: str, merge_bases: list[str], target_tip: str, paths: list[str], head_ref: str
) -> set[str]:
    return _held_by_target_branch(repo_dir, _Comparison(None, merge_bases, target_tip), paths, head_ref)


def _without_recorded_resolver_edits(
    context: FlowContext, comparison: _Comparison, changed: list[str], head_ref: str
) -> list[str]:
    plan_branch = (
        str(context.plan_branch)
        if context.plan_branch
        else _execution_parent_plan_branch(str(context.execution_branch or ""))
    )
    ops = _TargetOps(_read_target_tip, _held_by_target_for_tip, _recorded_target)
    if (part_checked := _without_recorded_part_merges(context, plan_branch, head_ref, ops)) is not None:
        return part_checked
    if not changed or not comparison.own_commits_after:
        return changed
    repo_dir = context.target_worktree
    own_commits = _merge_records_of(repo_dir, ["--topo-order", head_ref, "--not", comparison.own_commits_after])
    recorded = {commit: set(record.read() or ()) for commit, record in own_commits.items()}
    if not any(recorded.values()):
        return changed
    if edits := _recorded_resolver_edits(repo_dir, changed, recorded):
        context.log(
            "Stage 5: not a change of this pull request, a merge of the target branch the host recorded resolved: "
            f"{', '.join(sorted(edits))}"
        )
    return [path for path in changed if path not in edits]
