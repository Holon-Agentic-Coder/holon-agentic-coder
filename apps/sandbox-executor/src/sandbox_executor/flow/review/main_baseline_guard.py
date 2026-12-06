from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from sandbox_executor.flow.base_files import base_branch_name
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_failure_detail import short_sha
from sandbox_executor.flow.github.ci_head_checks import (
    HeadChecksProbe,
    _run_gh,
    is_failed,
    is_pending,
    probe_head_checks,
)
from sandbox_executor.flow.review.approval_gates import diff_gate_holds
from sandbox_executor.flow.review.ci_failure_routing import BLOCK, MAIN_BASELINE, FailedRun, record_routing
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.flow.target_sync_result import SyncResult
from sandbox_executor.git import run_git

GUARDED_CHECKS = ("hygiene", "unit")
MAX_BASELINE_LOG_READS = 5
MAX_PATHS_NAMED = 3
BASELINE_STATE_KEY = "main_baseline"
_PYTEST_SUMMARY_ENTRY = re.compile(r"\b(?:FAILED|ERROR) (\S+)")
_LINE_AND_COLUMN_SUFFIX = re.compile(r"(?::\d+)*:?$")
_TOKEN_WRAPPING = "\"'`()[]<>,;"
_GH_LINE_PREFIX = re.compile(r"^(?:[^\t]*\t[^\t]*\t)?\ufeff?(?:\d{4}-\d{2}-\d{2}T[\d:.]+Z ?)?")
_STEP_START = "##[group]Run "
_STEP_HEADER_END = "##[endgroup]"
_STEP_ERROR = "##[error]"
_MAKE_OWN_ERROR = re.compile(r"^make(?:\[\d+\])?: \*\*\* ")
_UNQUOTED_PATHS = ["-c", "core.quotePath=false"]

FailingPathsReader = Callable[[str | None], "tuple[str, ...] | None"]
ChangedPathsReader = Callable[[str, str], "tuple[str, ...] | None"]


@dataclass(frozen=True)
class BaselineSeams:
    proxy_env: Mapping[str, str] = field(default_factory=dict)
    target_head: Callable[[], str | None] | None = None
    probe: HeadChecksProbe | None = None
    failing_paths: FailingPathsReader | None = None
    changed_paths: ChangedPathsReader | None = None


@dataclass(frozen=True)
class BaselineVerdict:
    target_sha: str
    failing_checks: tuple[str, ...]
    failing_paths: tuple[str, ...]
    target_ref: str = "origin/main"

    def reason(self) -> str:
        named = ", ".join(self.failing_paths[:MAX_PATHS_NAMED])
        unnamed = len(self.failing_paths) - MAX_PATHS_NAMED
        paths = f"{named} and {unnamed} more" if unnamed > 0 else named
        return (
            f"{self.target_ref} {short_sha(self.target_sha)} is red on {', '.join(self.failing_checks)} at {paths}, "
            f"which this PR does not touch ({MAIN_BASELINE})"
        )

    def as_record(self) -> dict[str, Any]:
        return {
            "target_ref": self.target_ref,
            "target_sha": self.target_sha,
            "failing_checks": list(self.failing_checks),
            "failing_paths": list(self.failing_paths),
            "reason": self.reason(),
        }


def is_guarded_check(name: str) -> bool:
    return name.split(" (")[0].strip() in GUARDED_CHECKS


def _tracked_suffix(token: str, tracked: Collection[str]) -> str | None:
    segments = token.split("/")
    for start in range(len(segments)):
        candidate = "/".join(segments[start:])
        if candidate in tracked:
            return candidate
    return None


def _steps(log: str) -> list[list[str]]:
    steps: list[list[str]] = [[]]
    for raw in log.splitlines():
        line = _GH_LINE_PREFIX.sub("", raw)
        if line.startswith(_STEP_START):
            steps.append([])
        steps[-1].append(line)
    return steps


def _failed_output(step: Sequence[str]) -> Sequence[str]:
    errors = [index for index, line in enumerate(step) if line.startswith(_STEP_ERROR)]
    if not errors:
        return []
    header_end = next((index for index, line in enumerate(step) if line.startswith(_STEP_HEADER_END)), 0)
    # why: make closes every failed recipe with a line naming its Makefile, which is not what failed
    return [line for line in step[header_end + 1 : errors[-1] + 1] if not _MAKE_OWN_ERROR.match(line)]


def parse_failing_paths(log: str, tracked: Collection[str]) -> tuple[str, ...]:
    # why: gh can return the whole job log, where passing steps and echoed commands name paths that did not fail
    failed = "\n".join(line for step in _steps(log) for line in _failed_output(step))
    for tokens in (_PYTEST_SUMMARY_ENTRY.findall(failed), failed.split()):
        named = {
            path
            for token in tokens
            if (
                path := _tracked_suffix(
                    _LINE_AND_COLUMN_SUFFIX.sub("", token.strip(_TOKEN_WRAPPING).split("::")[0]), tracked
                )
            )
        }
        if named:
            return tuple(sorted(named))
    return ()


def gh_failing_paths_reader(
    repo_dir: str, proxy_env: Mapping[str, str] | None, tracked: Collection[str]
) -> FailingPathsReader:
    def failing_paths_of_run(run_id: str | None) -> tuple[str, ...] | None:
        if not run_id:
            return None
        try:
            res = _run_gh(["gh", "run", "view", str(run_id), "--log-failed"], repo_dir, proxy_env)
        except (OSError, subprocess.SubprocessError):
            return None
        return parse_failing_paths(res.stdout, tracked) if res.returncode == 0 else None

    return failing_paths_of_run


def _git_lines(repo_dir: str, args: list[str]) -> tuple[str, ...] | None:
    try:
        res = run_git(args, cwd=repo_dir, check=False)
    except (OSError, TimeoutError):
        return None
    return tuple(line for line in res.stdout.splitlines() if line) if res.returncode == 0 else None


def _target_head(context: FlowContext, seams: BaselineSeams) -> str | None:
    if seams.target_head is not None:
        return seams.target_head()
    target_ref = f"refs/remotes/origin/{base_branch_name(context)}^{{commit}}"
    resolved = _git_lines(context.target_worktree, ["rev-parse", "--verify", "-q", target_ref])
    return resolved[0] if resolved else None


def _pr_paths(repo_dir: str, seams: BaselineSeams, target_sha: str, head_sha: str) -> tuple[str, ...] | None:
    if seams.changed_paths is not None:
        return seams.changed_paths(target_sha, head_sha)
    return _git_lines(repo_dir, [*_UNQUOTED_PATHS, "diff", "--name-only", "--no-renames", f"{target_sha}...{head_sha}"])


def _tracked_paths(repo_dir: str, tree_shas: Iterable[str]) -> frozenset[str] | None:
    tracked: set[str] = set()
    for tree_sha in tree_shas:
        listed = _git_lines(repo_dir, [*_UNQUOTED_PATHS, "ls-tree", "-r", "--name-only", tree_sha])
        if listed is None:
            return None
        tracked.update(listed)
    return frozenset(tracked)


def _log_reader(repo_dir: str, seams: BaselineSeams, tree_shas: Iterable[str]) -> FailingPathsReader | None:
    if seams.failing_paths is not None:
        return seams.failing_paths
    tracked = _tracked_paths(repo_dir, tree_shas)
    return gh_failing_paths_reader(repo_dir, seams.proxy_env, tracked) if tracked else None


def _failing_paths_of_runs(run_ids: Iterable[str | None], reader: FailingPathsReader) -> tuple[str, ...] | None:
    distinct = list(dict.fromkeys(run_ids))
    if not distinct or len(distinct) > MAX_BASELINE_LOG_READS:
        return None
    named: set[str] = set()
    for run_id in distinct:
        paths = reader(run_id) if run_id else None
        # why: fail safe: a failure that names no readable path is never called inherited, so today's routing stays
        if not paths:
            return None
        named.update(paths)
    return tuple(sorted(named))


def _failed_guarded_checks(repo_dir: str, target_sha: str, seams: BaselineSeams) -> list[dict[str, Any]] | None:
    probe = seams.probe or (lambda sha: probe_head_checks(repo_dir, sha, seams.proxy_env))
    guarded = [check for check in probe(target_sha) or [] if is_guarded_check(str(check.get("name") or ""))]
    failed = [check for check in guarded if is_failed(check)]
    if not failed or any(is_pending(check) for check in guarded):
        return None
    return failed


def inspect_main_baseline(
    repo_dir: str, target_sha: str, pr_paths: Collection[str], seams: BaselineSeams
) -> BaselineVerdict | None:
    failed = _failed_guarded_checks(repo_dir, target_sha, seams)
    if failed is None:
        return None
    reader = _log_reader(repo_dir, seams, [target_sha])
    paths = _failing_paths_of_runs([check.get("run_id") for check in failed], reader) if reader else None
    if paths is None or set(paths) & set(pr_paths):
        return None
    return BaselineVerdict(target_sha, tuple(sorted({str(check.get("name")) for check in failed})), paths)


def _remember(context: FlowContext, head: str, verdict: BaselineVerdict) -> dict[str, Any]:
    record = {**verdict.as_record(), "head_sha": head}
    context.review_state[BASELINE_STATE_KEY] = record
    return record


def baseline_sync_refusal(
    context: FlowContext, probe: TargetProbe, seams: BaselineSeams | None = None
) -> SyncResult | None:
    repo_dir, head = context.target_worktree, probe.head_sha
    if context.dry_run or not probe.moved or not diff_gate_holds(context, repo_dir, head):
        return None
    seams = seams or BaselineSeams(proxy_env=review_proxy_env(context))
    pr_paths = _pr_paths(repo_dir, seams, probe.target_sha, head)
    verdict = inspect_main_baseline(repo_dir, probe.target_sha, pr_paths, seams) if pr_paths is not None else None
    if verdict is None:
        return None
    verdict = replace(verdict, target_ref=probe.target_ref)
    _remember(context, head, verdict)
    context.log(f"Target sync into the approved head {short_sha(head)} refused: {verdict.reason()}.")
    return SyncResult("deferred", head, head, probe.target_sha, probe=probe, error=verdict.reason())


def _inherited_from(
    context: FlowContext, head: str, runs: Sequence[FailedRun], seams: BaselineSeams
) -> BaselineVerdict | None:
    repo_dir, target_sha = context.target_worktree, _target_head(context, seams)
    pr_paths = _pr_paths(repo_dir, seams, target_sha, head) if target_sha else None
    reader = _log_reader(repo_dir, seams, [target_sha, head]) if target_sha and pr_paths is not None else None
    if not target_sha or pr_paths is None or reader is None:
        return None
    verdict = inspect_main_baseline(repo_dir, target_sha, pr_paths, replace(seams, failing_paths=reader))
    if verdict is None or not {run.name for run in runs} <= set(verdict.failing_checks):
        return None
    head_paths = _failing_paths_of_runs([run.run_id for run in runs], reader)
    if head_paths is None or not set(head_paths) <= set(verdict.failing_paths):
        return None
    return replace(verdict, target_ref=f"origin/{base_branch_name(context)}")


def inherited_failure(
    context: FlowContext, head: str | None, runs: Sequence[FailedRun], seams: BaselineSeams | None = None
) -> BaselineVerdict | None:
    if not head or not runs or not all(run.run_id and is_guarded_check(run.name) for run in runs):
        return None
    return _inherited_from(context, head, runs, seams or BaselineSeams(proxy_env=review_proxy_env(context)))


def record_baseline_block(
    context: FlowContext, head: str, runs: Sequence[FailedRun], verdict: BaselineVerdict
) -> dict[str, Any]:
    routing = record_routing(context, head, MAIN_BASELINE, BLOCK, runs)
    record = _remember(context, head, verdict)
    context.log(
        f"CI failure on {short_sha(head)} is inherited: {verdict.reason()}; the resolver is not dispatched "
        f"(routing row {routing.get('action_id') or 'not written'})."
    )
    return {"head_sha": head, "finding_ids": [], "reason": MAIN_BASELINE, BASELINE_STATE_KEY: record}
