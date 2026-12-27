from __future__ import annotations

import contextlib
import functools
import os
import shutil
import subprocess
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
from sandbox_executor.flow.review.streaming_drops import (
    _DroppedPatch,
    _format_drop_reason,
    _reconcile_unlanded_patches,
)
from sandbox_executor.flow.review.streaming_landing import _combined_tree_verifier, _CombinedVerifier
from sandbox_executor.flow.review.streaming_patches import _try_apply_patch
from sandbox_executor.flow.review.streaming_singles import _SingleTryContext, _SingleVerifier, _try_patches_singly
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.worktree_head import worktree_holding_branch

if TYPE_CHECKING:
    from sandbox_executor.flow.context import FlowContext

_WORKTREE_FAILURES = (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, LookupError)
_CONSOLIDATION_FAILURES = (*_WORKTREE_FAILURES, subprocess.SubprocessError)


class _VerdictRecorder:
    def __init__(self, verify: _TreeVerifier) -> None:
        self._verify = verify
        self.verdict: _ConsolidatedTreeVerdict | None = None

    def __call__(self, worktree: str) -> _ConsolidatedTreeVerdict:
        self.verdict = self._verify(worktree)
        return self.verdict

    def record(self, verdict: _ConsolidatedTreeVerdict) -> None:
        self.verdict = verdict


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
class _ConsolidationRequest:
    repo_dir: str
    branch: str
    base_sha: str
    patches: list[tuple[str, str]]
    message: str
    drops: list[_DroppedPatch] | None = None
    finding_ids_by_key: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    single_verify: _SingleVerifier | None = None
    message_for: Callable[[tuple[str, ...]], str] | None = None
    combined_verify: _CombinedVerifier | None = None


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
    new_snapshot, _paths = _try_apply_patch(worktree, patch_text, snapshot)
    if new_snapshot is None:
        raise ValueError("streaming patch did not apply cleanly")
    return new_snapshot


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


def _applied_finding_ids_and_severities(issues: Sequence[_Issue]) -> tuple[list[str], list[str]]:
    ids: list[str] = []
    severities: list[str] = []
    for issue in issues:
        disps = getattr(issue.outcome, "dispositions", ()) or ()
        applied = [d for d in disps if getattr(d, "disposition", None) == "applied"]
        if applied:
            ids.extend(str(d.id) for d in applied if getattr(d, "id", ""))
            severities.extend(str(d.severity) for d in applied if getattr(d, "severity", ""))
        else:
            ids.extend(str(f.id) for f in issue.findings if getattr(f, "id", ""))
            severities.extend(str(f.severity) for f in issue.findings if getattr(f, "severity", ""))
    return list(dict.fromkeys(ids)), severities


def _consolidated_message(iteration: int, ok: list[_Issue]) -> str:
    raw_ids, raw_severities = _applied_finding_ids_and_severities(ok)
    ids = ", ".join(raw_ids) or f"ITER-{iteration}"
    severities = raw_severities or ["nit"]
    worst = max(severities, key=lambda s: _SEVERITY_RANK.get(s, 1))
    return (
        f"fix(review): consolidate streaming resolver fixes {ids} (iteration {iteration})\n\n"
        f"Action-Origin: pr_review\nReview-Iteration: {iteration}\nReview-Finding-Ids: {ids}\n"
        f"Review-Severity: {worst}\n"
    )


def _append_drops(target: list[_DroppedPatch] | None, drops: Sequence[_DroppedPatch]) -> None:
    if target is not None:
        target.extend(drops)


def _apply_selective_patches(
    worktree: str,
    patches: list[tuple[str, str]],
    finding_ids_by_key: Mapping[str, tuple[str, ...]],
) -> tuple[list[tuple[str, str]], list[_DroppedPatch]]:
    snapshot = "HEAD"
    applied: list[tuple[str, str]] = []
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
        applied.append((key, text))
    return applied, drops


def _commit_and_verify(
    request: _ConsolidationRequest,
    worktree: str,
    expected: str,
    applied: list[tuple[str, str]],
    verify: _TreeVerifier | None,
) -> tuple[str, tuple[str, ...], list[_DroppedPatch], str | None]:
    msg_for = request.message_for or (lambda _keys: request.message)
    applied_keys = tuple(key for key, _ in applied)
    run_git(["commit", "-m", msg_for(applied_keys)], cwd=worktree, env=_review_git_env(os.environ))
    new_sha = run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=worktree).stdout.strip()
    if verify is None:
        return new_sha, applied_keys, [], None
    verdict = verify(worktree)
    if verdict.lint_passed and verdict.tests_passed:
        return new_sha, applied_keys, [], None
    if request.single_verify is not None and (len(applied) >= 2 or request.combined_verify is not None):
        ctx = _SingleTryContext(
            worktree,
            expected,
            request.finding_ids_by_key,
            request.single_verify,
            msg_for,
            combined_verify=request.combined_verify,
            initial_verdict=verdict,
        )
        s_sha, s_keys, s_drops, s_err, s_verdict = _try_patches_singly(ctx, applied)
        if s_verdict is not None and isinstance(verify, _VerdictRecorder):
            verify.record(s_verdict)
        return s_sha, s_keys, list(s_drops), s_err
    v_drops = [
        _DroppedPatch(
            key, request.finding_ids_by_key.get(key, ()), "failed_verification", verdict.output_tail, check=verdict.step
        )
        for key in applied_keys
    ]
    return expected, (), v_drops, f"{verdict.step} failed on the consolidated tree: {verdict.output_tail}"


def _advance_for_consolidation(
    request: _ConsolidationRequest,
    expected: str,
    new_sha: str,
) -> tuple[bool, str | None]:
    try:
        _advance_branch(request.repo_dir, request.branch, expected, new_sha)
    except _WORKTREE_FAILURES as exc:
        return False, redact_agent_secrets(str(exc))
    return True, None


def _build_consolidation_request(
    cfg: Any,
    ok: list[_Issue],
    drops: list[_DroppedPatch],
    single_verify: _SingleVerifier | None,
    round_issues: Sequence[_Issue],
) -> _ConsolidationRequest:
    branch = cfg.target.head_branch or str(cfg.context.execution_branch or "")
    by_key = {issue.issue_key: issue for issue in ok}
    fids_by_key = {issue.issue_key: tuple(dict.fromkeys(str(f.id) for f in issue.findings if f.id)) for issue in ok}
    patches = [(i.issue_key, i.patch) for i in ok if i.patch.strip()]
    combined_verify = getattr(cfg, "combined_verify_fn", None)
    if combined_verify is None and cfg.context.targeted_review_tests:
        combined_verify = _combined_tree_verifier(cfg.context, round_issues)
    return _ConsolidationRequest(
        cfg.context.target_worktree,
        branch,
        cfg.target.head_sha,
        patches,
        _consolidated_message(cfg.iteration, ok) if ok else "",
        drops=drops,
        finding_ids_by_key=fids_by_key,
        single_verify=single_verify,
        message_for=lambda keys: _consolidated_message(cfg.iteration, [by_key[k] for k in keys]),
        combined_verify=combined_verify,
    )


def _consolidate_in_worktree(
    request: _ConsolidationRequest,
    worktree: str,
    expected: str,
    verify: _TreeVerifier | None,
    drops: list[_DroppedPatch],
) -> tuple[str, tuple[str, ...], str | None, tuple[str, str]]:
    applied, apply_drops = _apply_selective_patches(worktree, request.patches, request.finding_ids_by_key)
    drops.extend(apply_drops)
    if not applied or not run_git(["status", "--porcelain"], cwd=worktree).stdout.strip():
        fallback = ("empty", "patch produced no diff")
        err = _format_drop_reason(drops[0]) if drops else fallback[1]
        return expected, (), err, fallback
    new_sha, candidate_keys, verify_drops, verify_err = _commit_and_verify(request, worktree, expected, applied, verify)
    drops.extend(verify_drops)
    if verify_err is not None or not candidate_keys:
        return expected, (), verify_err, ("failed_verification", verify_err or "verification failed")
    advanced, advance_err = _advance_for_consolidation(request, expected, new_sha)
    if not advanced:
        detail = advance_err or "branch ahead"
        return expected, (), detail, ("branch_ahead", detail)
    return new_sha, candidate_keys, None, ("consolidation_error", "")


def _consolidate_with_verification(
    request: _ConsolidationRequest, verify: _TreeVerifier | None
) -> tuple[str, tuple[str, ...], str | None]:
    repo_dir, base_sha = request.repo_dir, request.base_sha
    input_keys = tuple(key for key, _ in request.patches)
    if not _is_commit(repo_dir, base_sha):
        err = f"base '{base_sha}' is not a commit of '{repo_dir}'"
        _append_drops(
            request.drops,
            _reconcile_unlanded_patches(input_keys, (), (), request.finding_ids_by_key, ("consolidation_error", err)),
        )
        return base_sha, (), err
    expected = run_git(["rev-parse", "--verify", f"{base_sha}^{{commit}}"], cwd=repo_dir).stdout.strip()
    if not request.patches:
        return expected, (), None
    root, worktree = os.path.realpath(tempfile.mkdtemp(prefix="holon-stream-merge-")), ""
    drops: list[_DroppedPatch] = []
    landed_keys: tuple[str, ...] = ()
    fallback = ("consolidation_error", "consolidation failed")
    try:
        worktree = _create_worktree(repo_dir, expected, root, "consolidate")
        sha, landed_keys, err, fallback = _consolidate_in_worktree(request, worktree, expected, verify, drops)
        return sha, landed_keys, err
    except _CONSOLIDATION_FAILURES as exc:
        detail = redact_agent_secrets(str(exc))
        fallback = ("consolidation_error", detail)
        return expected, (), detail
    finally:
        reconciled = _reconcile_unlanded_patches(input_keys, landed_keys, drops, request.finding_ids_by_key, fallback)
        _append_drops(request.drops, reconciled)
        if worktree:
            _remove_worktree(repo_dir, worktree)
        shutil.rmtree(root, ignore_errors=True)
