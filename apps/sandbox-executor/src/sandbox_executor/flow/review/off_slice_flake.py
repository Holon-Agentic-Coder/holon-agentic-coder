from __future__ import annotations

from collections.abc import Sequence

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_failure_detail import short_sha
from sandbox_executor.flow.github.ci_head_checks import PASSING_CONCLUSIONS, is_pending, probe_head_checks
from sandbox_executor.flow.review.ci_failure_routing import _NOISE_OFF_SLICE, DEFECT, FailedRun
from sandbox_executor.flow.review.main_baseline_guard import (
    BaselineSeams,
    _failing_paths_of_runs,
    _log_reader,
    _pr_paths,
    _target_head,
    is_guarded_check,
)

_ClassifiedRun = tuple[FailedRun, str]


def _target_check_passed(repo_dir: str, target_sha: str, name: str, seams: BaselineSeams) -> bool:
    probe = seams.probe or (lambda sha: probe_head_checks(repo_dir, sha, seams.proxy_env))
    same_name = [check for check in probe(target_sha) or [] if str(check.get("name") or "") == name]
    if not same_name or any(is_pending(check) for check in same_name):
        return False
    return all(check.get("conclusion") in PASSING_CONCLUSIONS for check in same_name)


def _lone_failing_path(repo_dir: str, target_sha: str, head: str, run: FailedRun, seams: BaselineSeams) -> str | None:
    pr_paths = _pr_paths(repo_dir, seams, target_sha, head)
    reader = _log_reader(repo_dir, seams, [target_sha, head]) if pr_paths else None
    paths = _failing_paths_of_runs([run.run_id], reader) if reader else None
    # why: a second failing file is no longer a single flake, so it stays the slice's defect
    if not pr_paths or not paths or len(paths) != 1 or paths[0] in pr_paths:
        return None
    return paths[0]


def _off_slice_flake(context: FlowContext, head: str, run: FailedRun, seams: BaselineSeams) -> tuple[str, str] | None:
    if not head or not run.run_id or not is_guarded_check(run.name):
        return None
    repo_dir, target_sha = context.target_worktree, _target_head(context, seams)
    path = _lone_failing_path(repo_dir, target_sha, head, run, seams) if target_sha else None
    if not target_sha or path is None or not _target_check_passed(repo_dir, target_sha, run.name, seams):
        return None
    return path, target_sha


def _off_slice_class(context: FlowContext, head: str, runs: Sequence[FailedRun], cls: str, seams: BaselineSeams) -> str:
    if cls != DEFECT or len(runs) != 1:
        return cls
    run = runs[0]
    flake = _off_slice_flake(context, head, run, seams)
    if flake is None:
        return cls
    path, target_sha = flake
    context.log(
        f"CI failure on {short_sha(head)} in {run.name} names only {path}, which the slice does not change, "
        f"and {run.name} passed on the target {short_sha(target_sha)}: an off-slice flake, rerun once."
    )
    return _NOISE_OFF_SLICE


def _off_slice_classes(
    context: FlowContext, head: str, classes: Sequence[_ClassifiedRun], seams: BaselineSeams
) -> list[_ClassifiedRun]:
    if len(classes) != 1 or classes[0][1] != DEFECT:
        return list(classes)
    run, cls = classes[0]
    return [(run, _off_slice_class(context, head, [run], cls, seams))]
