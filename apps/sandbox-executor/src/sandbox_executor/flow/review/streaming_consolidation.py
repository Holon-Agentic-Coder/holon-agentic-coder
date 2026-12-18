from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.records import _SEVERITY_RANK
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_agent_secrets

if TYPE_CHECKING:
    from sandbox_executor.flow.review.consolidated_verification import _TreeVerifier

_WORKTREE_FAILURES = (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, LookupError)


# why: findings stay typed as report rows by their producers, but the consolidation module must not import the report
# why: model because that would grow the flow -> review_report import-cycle edge past its frozen ratchet baseline.
@dataclass
class _Issue:
    issue_key: str
    findings: tuple[Any, ...]
    check_name: str = ""
    outcome: ResolverOutcome = field(default_factory=ResolverOutcome)
    patch: str = ""


@dataclass(frozen=True)
class _ConsolidationRequest:
    repo_dir: str
    branch: str
    base_sha: str
    patches: list[tuple[str, str]]
    message: str


def _resolve_commit(cwd: str, ref: str) -> str:
    return run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=cwd).stdout.strip()


def _is_commit(repo_dir: str, sha: str) -> bool:
    if not repo_dir or not sha or not os.path.exists(os.path.join(repo_dir, ".git")):
        return False
    return run_git(["rev-parse", "--verify", f"{sha}^{{commit}}"], cwd=repo_dir, check=False).returncode == 0


def _create_worktree(repo_dir: str, base_sha: str, root: str, issue_key: str) -> str:
    if not _is_commit(repo_dir, base_sha):
        raise ValueError(f"base '{base_sha}' is not a commit of '{repo_dir}'")
    slug = "".join(ch if ch.isalnum() else "-" for ch in issue_key).strip("-")[:40] or "issue"
    path = tempfile.mkdtemp(prefix=f"wt-{slug}-", dir=root)
    run_git(["worktree", "add", "--detach", path, _resolve_commit(repo_dir, base_sha)], cwd=repo_dir)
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
        # why: restored and the failure raised; _consolidate then refuses to commit that dirtied worktree at all.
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
    run_git(["update-ref", f"refs/heads/{branch}", new_sha, base_sha], cwd=repo_dir)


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
    expected = _resolve_commit(repo_dir, base_sha)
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
        new_sha = _resolve_commit(worktree, "HEAD")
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


def _consolidate(
    repo_dir: str, branch: str, base_sha: str, patches: list[tuple[str, str]], message: str
) -> tuple[str, tuple[str, ...], str | None]:
    return _consolidate_with_verification(_ConsolidationRequest(repo_dir, branch, base_sha, patches, message), None)
