from __future__ import annotations

import logging
import os
import re
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sandbox_executor.git import branch_exists, resolve_ref, run_git
from sandbox_executor.git_flow import (
    checked_out_branch,
    is_bare_repository,
    is_working_tree,
    normalise_base_branch,
    worktree_toplevel,
)
from sandbox_executor.redaction import redact_agent_secrets

logger = logging.getLogger(__name__)

_START_POINT_FALLBACKS = ("origin/main", "main", "HEAD", "master")

__all__ = [
    "derive_worktree_layout",
    "ensure_flow_worktree_off_default",
    "ensure_pr_worktree",
    "ensure_worktree",
    "ephemeral_reviewer_worktree",
    "fetch_origin_branch",
    "find_worktree_for_branch",
    "provision_reviewer_worktree",
    "prune_reviewer_worktree",
    "prune_worktrees",
    "resolve_review_worktree",
]


def prune_worktrees(target_worktree: str) -> None:
    if not target_worktree or not os.path.exists(target_worktree):
        return
    res = run_git(["worktree", "prune"], cwd=target_worktree, check=False)
    if res.returncode == 0:
        logger.debug("Pruned stale worktrees in %s", target_worktree)
    else:
        logger.warning("git worktree prune failed in %s: %s", target_worktree, res.stderr.strip())


def derive_worktree_layout(base_target_worktree: str, slug: str) -> tuple[str, str]:
    clean_slug = re.sub(r"[^a-zA-Z0-9_\-]+", "-", slug.strip()).strip("-") or "flow"
    branch_name = f"flow-{clean_slug}"

    resolved_base = Path(base_target_worktree).resolve()
    if not os.path.exists(base_target_worktree) and resolved_base.name == branch_name:
        worktree_path = resolved_base
    else:
        parent_dir = resolved_base.parent
        worktree_path = parent_dir / branch_name

    return os.path.normpath(str(worktree_path)), branch_name


def _resolve_base_git_dir(target_worktree: str) -> str:
    if os.path.exists(target_worktree) and (
        is_bare_repository(target_worktree) or (Path(target_worktree) / ".git").exists()
    ):
        return os.path.abspath(target_worktree)

    curr = Path(target_worktree).resolve()
    while curr != curr.parent:
        if is_bare_repository(str(curr)) or (curr / ".git").exists():
            return str(curr)
        curr = curr.parent

    res = run_git(["rev-parse", "--git-dir"], cwd=".", check=False)
    if res.returncode == 0:
        top_res = run_git(["rev-parse", "--show-toplevel"], cwd=".", check=False)
        if top_res.returncode == 0 and top_res.stdout.strip():
            return os.path.abspath(top_res.stdout.strip())
        return os.path.abspath(res.stdout.strip())

    raise RuntimeError(f"Unable to resolve a valid Git repository from directory: '{target_worktree}'")


def _resolve_start_point(base_git_dir: str, *preferred: str) -> str:
    candidates = [*preferred, *_START_POINT_FALLBACKS]
    for candidate in candidates:
        if candidate and resolve_ref(base_git_dir, candidate) is not None:
            return candidate
    return "HEAD"


def ensure_worktree(target_worktree: str, slug: str, target_branch: str = "origin/main") -> str:
    clean_slug = slug.strip()
    if not clean_slug:
        raise ValueError("Intent slug must be non-empty to ensure worktree.")

    if os.path.exists(target_worktree) and is_working_tree(target_worktree):
        return os.path.abspath(target_worktree)

    base_git_dir = _resolve_base_git_dir(target_worktree)
    prune_worktrees(base_git_dir)

    worktree_path, branch_name = derive_worktree_layout(target_worktree, clean_slug)
    if os.path.exists(worktree_path) and is_working_tree(worktree_path):
        return os.path.abspath(worktree_path)

    return _attach_or_create_worktree(base_git_dir, worktree_path, branch_name, (target_branch,))


def _attach_or_create_worktree(
    base_git_dir: str,
    worktree_path: str,
    branch_name: str,
    preferred_start_points: tuple[str, ...],
) -> str:
    os.makedirs(os.path.dirname(worktree_path), exist_ok=True)

    if not branch_exists(base_git_dir, branch_name, check_remote=True):
        start_point = _resolve_start_point(base_git_dir, *preferred_start_points)
        run_git(
            ["worktree", "add", "--no-track", "-b", branch_name, worktree_path, start_point],
            cwd=base_git_dir,
            check=True,
        )
        logger.info(
            "Created worktree at '%s' on new branch '%s' from '%s'",
            worktree_path,
            branch_name,
            start_point,
        )
    else:
        run_git(["worktree", "add", worktree_path, branch_name], cwd=base_git_dir, check=True)
        logger.info("Attached worktree at '%s' to existing branch '%s'", worktree_path, branch_name)

    return os.path.abspath(worktree_path)


def ensure_flow_worktree_off_default(default_worktree: str, slug: str, target_branch: str | None) -> str:
    if not slug.strip():
        raise ValueError("Intent slug must be non-empty to provision a flow worktree.")
    base = normalise_base_branch(target_branch)
    toplevel = worktree_toplevel(default_worktree)
    prune_worktrees(toplevel)
    worktree_path, branch_name = derive_worktree_layout(toplevel, slug)
    if os.path.exists(worktree_path):
        if not is_working_tree(worktree_path):
            raise RuntimeError(
                f"Flow worktree path '{worktree_path}' exists but is not a git working tree; move it aside or "
                f"attach it with 'git worktree add {worktree_path} {branch_name}'."
            )
        if checked_out_branch(worktree_path) == base:
            raise RuntimeError(
                f"Flow worktree '{worktree_path}' has the base branch '{base}' checked out; check out "
                f"'{branch_name}' in it or remove it with 'git worktree remove {worktree_path}'."
            )
        logger.info("Reused flow worktree at '%s'", worktree_path)
        return os.path.abspath(worktree_path)
    if resolve_ref(toplevel, f"origin/{base}") is None:
        logger.warning("'origin/%s' does not resolve in '%s'; the flow branch starts from a fallback.", base, toplevel)
    return _attach_or_create_worktree(toplevel, worktree_path, branch_name, (f"origin/{base}", base))


def find_worktree_for_branch(worktree: str, branch: str) -> str | None:
    if not worktree or not os.path.isdir(worktree) or not branch.strip():
        return None
    res = run_git(["worktree", "list", "--porcelain"], cwd=worktree, check=False)
    if res.returncode != 0:
        return None
    path: str | None = None
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :]
        elif line == f"branch refs/heads/{branch.strip()}" and path and os.path.isdir(path):
            return os.path.normpath(path)
    return None


def ensure_pr_worktree(worktree: str, pr_number: int, head_branch: str) -> str:
    toplevel = worktree_toplevel(worktree)
    prune_worktrees(toplevel)
    existing = find_worktree_for_branch(toplevel, head_branch)
    if existing:
        logger.info("Reused worktree '%s' for PR #%s (%s)", existing, pr_number, head_branch)
        return existing
    slug = re.sub(r"[^a-zA-Z0-9_\-]+", "-", head_branch.strip()).strip("-") or "head"
    path = os.path.join(os.path.dirname(toplevel), f"pr{pr_number}-{slug}")
    if os.path.exists(path):
        raise RuntimeError(
            f"PR worktree path '{path}' exists but does not have '{head_branch}' checked out; check the branch out "
            f"in it or remove it with 'git worktree remove {path}'."
        )
    run_git(
        ["fetch", "--no-tags", "origin", f"+refs/heads/{head_branch}:refs/remotes/origin/{head_branch}"],
        cwd=toplevel,
        check=False,
        timeout=300,
    )
    if not branch_exists(toplevel, head_branch, check_remote=True):
        raise RuntimeError(
            f"PR #{pr_number} head branch '{head_branch}' exists neither locally nor on origin (a fork PR?); check it "
            "out in a worktree and pass --target-worktree <path>."
        )
    return _attach_or_create_worktree(toplevel, path, head_branch, (f"origin/{head_branch}",))


def resolve_review_worktree(worktree: str, head_branch: str, pr_number: int | None = None) -> str:
    if checked_out_branch(worktree) == head_branch:
        return worktree_toplevel(worktree)
    existing = find_worktree_for_branch(worktree, head_branch)
    if existing:
        return existing
    if pr_number is not None:
        return ensure_pr_worktree(worktree, pr_number, head_branch)
    raise RuntimeError(
        f"No worktree has branch '{head_branch}' checked out; the review-loop container reviews a host worktree in "
        f"place. Create one with 'git worktree add <path> {head_branch}' and pass --target-worktree <path>."
    )


def _reviewer_worktree_path(worktree: str, index: int) -> str:
    if isinstance(index, bool) or not isinstance(index, int) or index < 1:
        raise ValueError(f"reviewer index must be a positive integer, got {index!r}")
    return f"{worktree_toplevel(worktree)}-rev{index}"


def prune_reviewer_worktree(worktree: str, index: int) -> None:
    path = _reviewer_worktree_path(worktree, index)
    if os.path.exists(path):
        res = run_git(["worktree", "remove", "--force", path], cwd=worktree, check=False)
        if res.returncode != 0:
            logger.warning("git worktree remove failed for '%s': %s", path, res.stderr.strip())
    prune_worktrees(worktree)


def provision_reviewer_worktree(worktree: str, index: int) -> str:
    path = _reviewer_worktree_path(worktree, index)
    prune_reviewer_worktree(worktree, index)
    run_git(["worktree", "add", "--detach", path, "HEAD"], cwd=worktree, check=True)
    return os.path.abspath(path)


@contextmanager
def ephemeral_reviewer_worktree(worktree: str, index: int) -> Generator[str]:
    path = provision_reviewer_worktree(worktree, index)
    try:
        yield path
    finally:
        prune_reviewer_worktree(worktree, index)


def fetch_origin_branch(worktree: str, branch: str) -> None:
    res = run_git(
        ["fetch", "--no-tags", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
        cwd=worktree,
        check=False,
    )
    if res.returncode != 0:
        detail = redact_agent_secrets((res.stderr or "").strip()) or f"exit code {res.returncode}"
        raise RuntimeError(f"could not fetch branch '{branch}' from origin into '{worktree}': {detail}")
