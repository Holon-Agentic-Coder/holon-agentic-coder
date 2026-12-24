from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.merge import (
    GhRunner,
    _bare_branch,
    _guard,
    gh_runner,
    merge_branch_detailed,
    view_pr,
)
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.streaming_consolidation import _create_worktree, _remove_worktree
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_agent_secrets

_PARENT_SYNC_KEY = "parent_sync"
_FULL, _TARGETED = "full", "targeted"
_MATCH_HEAD_FLAG = "--match-head-commit"
_UNRUNNABLE = (RuntimeError, TimeoutError, OSError, ValueError)
_TestRequest = dict[str, tuple[list[str], list[str]]]


class _Measurement(Protocol):
    @property
    def exit_code(self) -> int: ...

    @property
    def rate(self) -> float | None: ...

    @property
    def run_error(self) -> str | None: ...


# why: unset, the review gate's measurement is resolved at call time, so the suite-wide test fixture that replaces it
# why: also keeps this path from starting a real suite.
run_synced_head_tests: Callable[..., _Measurement] | None = None


@dataclass(frozen=True)
class _ParentSyncGate:
    error: str | None
    gh: GhRunner


def _merge_head_named_by(args: list[str]) -> str:
    after_flag = args[args.index(_MATCH_HEAD_FLAG) + 1 :] if _MATCH_HEAD_FLAG in args else []
    return after_flag[0] if after_flag else ""


def _only_tested_head(gh: GhRunner, tested_head: str | None) -> GhRunner:
    def merging_only_the_tested_head(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        if args[:2] != ["pr", "merge"]:
            return gh(args, cwd)
        named_head = _merge_head_named_by(args)
        if tested_head and named_head == tested_head:
            return gh(args, cwd)
        tested = f"passed on '{tested_head}'" if tested_head else "passed on no head of this pull request"
        refusal = f"refusing to merge head '{named_head}': the re-test after the parent sync {tested}"
        return subprocess.CompletedProcess(["gh", *args[:3]], 1, "", refusal)

    return merging_only_the_tested_head


def _syncable_pr(repo_dir: str, entry: dict[str, Any], plan_branch: str, gh: GhRunner) -> tuple[bool, str | None]:
    pr = view_pr(repo_dir, str(entry.get("pr_number")), gh)
    if pr is None or str(pr.get("state") or "").upper() != "OPEN":
        return False, None
    # why: the guarded merge's own rule decides, so only a pull request it would bring the plan branch into is synced.
    refusal, default_branch = _guard(repo_dir, pr, plan_branch, str(entry.get("execution_branch") or ""), gh)
    return refusal is None, default_branch


def _recorded_pass_covers(entry: dict[str, Any], synced_head: str, required_mode: str) -> bool:
    recorded = entry.get(_PARENT_SYNC_KEY)
    if not isinstance(recorded, Mapping) or recorded.get("head") != synced_head:
        return False
    return recorded.get("mode") in (_FULL, required_mode)


def _test_request(context: FlowContext, parent_tip: str, synced_head: str) -> _TestRequest:
    if not context.targeted_review_tests:
        return {}
    diff = run_git(
        ["diff", "--name-only", "-z", "--no-renames", parent_tip, synced_head],
        cwd=context.target_worktree,
        check=False,
    )
    if diff.returncode != 0:
        return {}
    # why: only the plain pair crosses to the measurement seam, where the one selection rule lives.
    return {_TARGETED: (sorted(path for path in diff.stdout.split("\0") if path), [])}


def _measured_in_detached_worktree(repo_dir: str, synced_head: str, request: _TestRequest) -> tuple[str, _Measurement]:
    with tempfile.TemporaryDirectory(prefix="holon-child-retest-", ignore_cleanup_errors=True) as root:
        worktree = _create_worktree(repo_dir, synced_head, root, "child-retest")
        try:
            run_tests = run_synced_head_tests or local_tests.run_measurement
            measurement = run_tests(worktree, **request)
            selected_no_test = measurement.run_error and measurement.rate is None and measurement.exit_code == 0
            if not (request and selected_no_test):
                return (_TARGETED if request else _FULL), measurement
            # why: a selection that names no test measures nothing on the synced head, so the full suite decides.
            return _FULL, run_tests(worktree)
        finally:
            _remove_worktree(repo_dir, worktree)


def _retest(repo_dir: str, synced_head: str, request: _TestRequest) -> tuple[str, str | None]:
    head, mode = synced_head[:12], _TARGETED if request else _FULL
    try:
        mode, measurement = _measured_in_detached_worktree(repo_dir, synced_head, request)
    except _UNRUNNABLE as exc:
        return mode, f"the tests could not run on the synced head {head}: {type(exc).__name__}: {exc}"
    if measurement.run_error:
        return mode, f"the tests could not run on the synced head {head}: {measurement.run_error}"
    if measurement.exit_code != 0 or measurement.rate != 1.0:
        outcome = f"exit code {measurement.exit_code}, pass rate {measurement.rate}"
        return mode, f"the tests failed on the synced head {head} ({outcome})"
    return mode, None


def _blocked(entry: dict[str, Any], plan_branch: str, gh: GhRunner, detail: str) -> _ParentSyncGate:
    reason = redact_agent_secrets(detail)
    entry.pop(_PARENT_SYNC_KEY, None)
    # why: stay review_done so a resume retries the sync, the re-test and the guarded merge, not the child's stages.
    entry["merge_error"] = reason
    error = f"could not be merged into '{plan_branch}' (PR #{entry['pr_number']}): {reason}"
    return _ParentSyncGate(error, _only_tested_head(gh, None))


def _sync_and_retest_child(context: FlowContext, payload: dict[str, Any], entry: dict[str, Any]) -> _ParentSyncGate:
    repo_dir, plan_branch = context.target_worktree, str(payload["plan_branch"])
    gh = gh_runner(None)
    syncable, default_branch = _syncable_pr(repo_dir, entry, plan_branch, gh)
    if not syncable:
        return _ParentSyncGate(None, _only_tested_head(gh, None))
    synced = merge_branch_detailed(
        repo_dir,
        _bare_branch(plan_branch),
        _bare_branch(entry["execution_branch"]),
        f"merge: bring {plan_branch} in",
        default_branch,
    )
    if synced.target_sha is None:
        return _blocked(entry, plan_branch, gh, f"bringing '{plan_branch}' into the child failed: {synced.reason}")
    synced_head, parent_tip = synced.target_sha, str(synced.source_sha or "")
    if not _recorded_pass_covers(entry, synced_head, _TARGETED if context.targeted_review_tests else _FULL):
        mode, failure = _retest(repo_dir, synced_head, _test_request(context, parent_tip, synced_head))
        if failure:
            return _blocked(entry, plan_branch, gh, failure)
        entry[_PARENT_SYNC_KEY] = {"head": synced_head, "parent_tip": parent_tip, "mode": mode}
        entry.pop("merge_error", None)
        context.log(f"Stage 3: sub-intent '{entry['slug']}' passed its {mode} tests on the synced head {synced_head}.")
    return _ParentSyncGate(None, _only_tested_head(gh, synced_head))
