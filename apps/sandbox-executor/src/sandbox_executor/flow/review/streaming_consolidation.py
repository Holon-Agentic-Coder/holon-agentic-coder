from __future__ import annotations

import contextlib
import functools
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review import test_run_record as run_record
from sandbox_executor.flow.review.consolidated_verification import (
    _ConsolidatedTreeVerdict,
    _TreeVerifier,
    _verify_consolidated_tree,
    _verify_targeted_tree,
)
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.records import _SEVERITY_RANK
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_drops import _DroppedPatch, _format_drop_reason
from sandbox_executor.flow.review.streaming_patches import _conflict_paths
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.worktree_head import worktree_holding_branch

if TYPE_CHECKING:
    from sandbox_executor.flow.context import FlowContext

_WORKTREE_FAILURES = (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, LookupError)


class _VerdictRecorder:
    def __init__(self, verify: _TreeVerifier) -> None:
        self._verify = verify
        self.verdict: _ConsolidatedTreeVerdict | None = None

    def __call__(self, worktree: str) -> _ConsolidatedTreeVerdict:
        self.verdict = self._verify(worktree)
        return self.verdict


def _consolidated_tree_verifier(context: FlowContext, findings: Sequence[Any]) -> _TreeVerifier:
    if not context.targeted_review_tests:
        return _verify_consolidated_tree
    named = sorted({row.path for row in findings if row.path})
    # why: the consolidated commit is part of the branch diff, so its changed modules select tests here too.
    return functools.partial(
        _verify_targeted_tree,
        lambda tree: local_tests.run_measurement(tree, **local_tests._targeted_request(context, tree, named)),
    )


def _note_consolidated_verdict(context: FlowContext, iteration: int, verdict: _ConsolidatedTreeVerdict | None) -> None:
    reported = verdict.reported_test_run() if verdict is not None else {}
    run = run_record._started_test_run(run_record._SOURCE_CONSOLIDATED_TREE, reported, iteration)
    run_record._note_test_run(context, run)
    if verdict is not None and not verdict.tests_measured:
        context.log(
            "[Review Loop] Consolidated tree: no targeted tests selected, so tests were not measured; "
            "merge-request CI runs every test."
        )


# why: findings stay typed as report rows by their producers, but the consolidation module must not import the report
# why: model because that would grow the flow -> review_report import-cycle edge past its frozen ratchet baseline.
@dataclass
class _Issue:
    issue_key: str
    findings: tuple[Any, ...]
    check_name: str = ""
    outcome: ResolverOutcome = field(default_factory=ResolverOutcome)
    patch: str = ""
    check_names: tuple[str, ...] = ()
    empty_reason: str = ""


@dataclass(frozen=True)
class _SelectiveResult:
    head_sha: str
    applied: tuple[str, ...]
    drops: tuple[_DroppedPatch, ...]
    error: str | None = None


@dataclass(frozen=True)
class _ConsolidationRequest:
    repo_dir: str
    branch: str
    base_sha: str
    patches: list[tuple[str, str]]
    message: str


def _is_commit(repo_dir: str, sha: str) -> bool:
    if not repo_dir or not sha or not os.path.exists(os.path.join(repo_dir, ".git")):
        return False
    return run_git(["rev-parse", "--verify", f"{sha}^{{commit}}"], cwd=repo_dir, check=False).returncode == 0


def _create_worktree(repo_dir: str, base_sha: str, root: str, issue_key: str) -> str:
    if not _is_commit(repo_dir, base_sha):
        raise ValueError(f"base '{base_sha}' is not a commit of '{repo_dir}'")
    slug = "".join(ch if ch.isalnum() else "-" for ch in issue_key).strip("-")[:40] or "issue"
    path = tempfile.mkdtemp(prefix=f"wt-{slug}-", dir=root)
    base_commit = run_git(["rev-parse", "--verify", f"{base_sha}^{{commit}}"], cwd=repo_dir).stdout.strip()
    run_git(["worktree", "add", "--detach", path, base_commit], cwd=repo_dir)
    return path


def _remove_worktree(repo_dir: str, path: str) -> None:
    with contextlib.suppress(RuntimeError, OSError):
        run_git(["worktree", "remove", "--force", path], cwd=repo_dir, check=False)
    if path and os.path.exists(path):
        shutil.rmtree(path, ignore_errors=True)
    with contextlib.suppress(RuntimeError, OSError):
        run_git(["worktree", "prune"], cwd=repo_dir, check=False)


def _apply_patch(worktree: str, patch_text: str, snapshot: str) -> str:
    handle, patch_file = tempfile.mkstemp(prefix="holon-stream-", suffix=".diff")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(patch_text)
        # why: a failed --3way apply leaves conflict markers staged in the worktree, so the pre-patch snapshot is
        # why: restored and the failure raised; _consolidate_with_verification then refuses to commit that dirtied
        # why: worktree at all.
        if run_git(["apply", "--3way", patch_file], cwd=worktree, check=False).returncode != 0:
            run_git(["read-tree", "--reset", "-u", snapshot], cwd=worktree, check=False)
            run_git(["clean", "-fd"], cwd=worktree, check=False)
            raise ValueError("streaming patch did not apply cleanly")
        run_git(["add", "-A"], cwd=worktree)
        return run_git(["write-tree"], cwd=worktree).stdout.strip()
    finally:
        with contextlib.suppress(OSError):
            os.remove(patch_file)


def _advance_branch(repo_dir: str, branch: str, base_sha: str, new_sha: str) -> None:
    if not branch:
        return
    if run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, check=False).stdout.strip() == branch:
        run_git(["merge", "--ff-only", new_sha], cwd=repo_dir)
        return
    holder = worktree_holding_branch(repo_dir, branch)
    if holder is None:
        run_git(["update-ref", f"refs/heads/{branch}", new_sha, base_sha], cwd=repo_dir)
        return
    _fast_forward_holder(holder, branch, base_sha, new_sha)


# why: moving the ref under the worktree that holds the branch would leave its index and files at the old head
def _fast_forward_holder(holder: str, branch: str, base_sha: str, new_sha: str) -> None:
    if not os.path.isdir(holder):
        raise ValueError(f"'{branch}' is checked out in '{holder}', which is not reachable; the branch was not moved")
    holder_head = run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=holder, check=False).stdout.strip()
    if holder_head != base_sha:
        raise ValueError(f"'{branch}' moved in '{holder}' to {holder_head[:12]} during consolidation; it was not moved")
    run_git(["merge", "--ff-only", new_sha], cwd=holder)


def _consolidated_message(iteration: int, ok: list[_Issue]) -> str:
    ids = ", ".join(dict.fromkeys(f.id for i in ok for f in i.findings if f.id)) or f"ITER-{iteration}"
    severities = [f.severity for i in ok for f in i.findings if f.severity] or ["nit"]
    worst = max(severities, key=lambda s: _SEVERITY_RANK.get(s, 1))
    return (
        f"fix(review): consolidate streaming resolver fixes {ids} (iteration {iteration})\n\n"
        f"Action-Origin: pr_review\nReview-Iteration: {iteration}\nReview-Finding-Ids: {ids}\n"
        f"Review-Severity: {worst}\n"
    )


def _verification_failure(verify: _TreeVerifier, worktree: str) -> str | None:
    verdict = verify(worktree)
    if verdict.lint_passed and verdict.tests_passed:
        return None
    return f"{verdict.step} failed on the consolidated tree: {verdict.output_tail}"


def _consolidate_with_verification(
    request: _ConsolidationRequest, verify: _TreeVerifier | None
) -> tuple[str, tuple[str, ...], str | None]:
    repo_dir, branch, base_sha = request.repo_dir, request.branch, request.base_sha
    if not _is_commit(repo_dir, base_sha):
        return base_sha, (), f"base '{base_sha}' is not a commit of '{repo_dir}'"
    expected = run_git(["rev-parse", "--verify", f"{base_sha}^{{commit}}"], cwd=repo_dir).stdout.strip()
    root, worktree = tempfile.mkdtemp(prefix="holon-stream-merge-"), ""
    applied: list[str] = []
    try:
        worktree = _create_worktree(repo_dir, expected, root, "consolidate")
        snapshot = "HEAD"
        for key, text in request.patches:
            if not text.strip():
                continue
            snapshot = _apply_patch(worktree, text, snapshot)
            applied.append(key)
        if not run_git(["status", "--porcelain"], cwd=worktree).stdout.strip():
            return expected, tuple(applied), None
        run_git(["commit", "-m", request.message], cwd=worktree, env=_review_git_env(os.environ))
        new_sha = run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=worktree).stdout.strip()
        failure = _verification_failure(verify, worktree) if verify is not None else None
        if failure is not None:
            return expected, (), failure
        _advance_branch(repo_dir, branch, expected, new_sha)
        return new_sha, tuple(applied), None
    except _WORKTREE_FAILURES as exc:
        return expected, (), redact_agent_secrets(str(exc))
    finally:
        if worktree:
            _remove_worktree(repo_dir, worktree)
        shutil.rmtree(root, ignore_errors=True)


def _try_apply_patch(worktree: str, patch_text: str, snapshot: str) -> tuple[str | None, tuple[str, ...]]:
    handle, patch_file = tempfile.mkstemp(prefix="holon-stream-", suffix=".diff")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(patch_text)
        proc = run_git(["apply", "--3way", patch_file], cwd=worktree, check=False)
        if proc.returncode != 0:
            paths = _conflict_paths(worktree, patch_text, proc.stderr or "")
            run_git(["read-tree", "--reset", "-u", snapshot], cwd=worktree, check=False)
            run_git(["clean", "-fd"], cwd=worktree, check=False)
            return None, paths
        run_git(["add", "-A"], cwd=worktree)
        return run_git(["write-tree"], cwd=worktree).stdout.strip(), ()
    finally:
        with contextlib.suppress(OSError):
            os.remove(patch_file)


def _apply_selective_patches(
    worktree: str,
    patches: list[tuple[str, str]],
    finding_ids_by_key: Mapping[str, tuple[str, ...]],
) -> tuple[list[str], list[_DroppedPatch]]:
    snapshot = "HEAD"
    applied: list[str] = []
    drops: list[_DroppedPatch] = []
    for key, text in patches:
        fids = finding_ids_by_key.get(key, ())
        if not text.strip():
            drops.append(_DroppedPatch(key, fids, "empty", "empty patch"))
            continue
        new_snapshot, paths = _try_apply_patch(worktree, text, snapshot)
        if new_snapshot is None:
            drops.append(_DroppedPatch(key, fids, "conflict", ", ".join(paths), paths=paths))
            continue
        snapshot = new_snapshot
        applied.append(key)
    return applied, drops


def _consolidate_selectively(
    request: _ConsolidationRequest,
    finding_ids_by_key: Mapping[str, tuple[str, ...]],
    verify: _TreeVerifier | None,
    message_for: Callable[[tuple[str, ...]], str] | None = None,
) -> _SelectiveResult:
    repo_dir, branch, base_sha = request.repo_dir, request.branch, request.base_sha
    if not _is_commit(repo_dir, base_sha):
        return _SelectiveResult(base_sha, (), (), f"base '{base_sha}' is not a commit of '{repo_dir}'")
    expected = run_git(["rev-parse", "--verify", f"{base_sha}^{{commit}}"], cwd=repo_dir).stdout.strip()
    root, worktree = tempfile.mkdtemp(prefix="holon-stream-merge-"), ""
    drops: list[_DroppedPatch] = []
    try:
        worktree = _create_worktree(repo_dir, expected, root, "consolidate")
        applied, drops = _apply_selective_patches(worktree, request.patches, finding_ids_by_key)
        if not applied or not run_git(["status", "--porcelain"], cwd=worktree).stdout.strip():
            for key in applied:
                drops.append(_DroppedPatch(key, finding_ids_by_key.get(key, ()), "empty", "patch produced no diff"))
            return _SelectiveResult(expected, (), tuple(drops), _format_drop_reason(drops[0]) if drops else None)
        msg = message_for(tuple(applied)) if message_for is not None else request.message
        run_git(["commit", "-m", msg], cwd=worktree, env=_review_git_env(os.environ))
        new_sha = run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=worktree).stdout.strip()
        if verify is not None:
            verdict = verify(worktree)
            if not (verdict.lint_passed and verdict.tests_passed):
                for key in applied:
                    fids = finding_ids_by_key.get(key, ())
                    drops.append(
                        _DroppedPatch(key, fids, "failed_verification", verdict.output_tail, check=verdict.step)
                    )
                failure = f"{verdict.step} failed on the consolidated tree: {verdict.output_tail}"
                return _SelectiveResult(expected, (), tuple(drops), failure)
        _advance_branch(repo_dir, branch, expected, new_sha)
        return _SelectiveResult(new_sha, tuple(applied), tuple(drops), None)
    except _WORKTREE_FAILURES as exc:
        return _SelectiveResult(expected, (), tuple(drops), redact_agent_secrets(str(exc)))
    finally:
        if worktree:
            _remove_worktree(repo_dir, worktree)
        shutil.rmtree(root, ignore_errors=True)


def _consolidate_passing_patches(
    request: _ConsolidationRequest, ok: list[_Issue], verify: _TreeVerifier | None, iteration: int
) -> _SelectiveResult:
    by_key = {issue.issue_key: issue for issue in ok}
    finding_ids_by_key = {
        issue.issue_key: tuple(dict.fromkeys(str(finding.id) for finding in issue.findings if finding.id))
        for issue in ok
    }
    return _consolidate_selectively(
        request,
        finding_ids_by_key,
        verify,
        lambda keys: _consolidated_message(iteration, [by_key[key] for key in keys]),
    )
