from __future__ import annotations

import logging
import os

from sandbox_executor.calibration import calibration_commit_env
from sandbox_executor.failure_mode_leftovers import FAILURE_MODES_DIR, remove_untracked_failure_mode_leftovers
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_agent_secrets

logger = logging.getLogger(__name__)

_CANDIDATE_DIRS = ("holon-knowledge/kb", "holon-knowledge/wisdom")
# why: per-flow failure modes are promoted on main only (hac#889), never committed in flow PRs.
_EXCLUDED_FAILURE_MODES_PATHSPEC = ":(exclude)holon-knowledge/kb/failure_modes"


def _staged_commit_pathspecs(repo_dir: str, existing_paths: list[str]) -> list[str]:
    pathspecs = [*existing_paths, _EXCLUDED_FAILURE_MODES_PATHSPEC]
    staged = run_git(["diff", "--cached", "--name-only", "--", *pathspecs], cwd=repo_dir, check=False)
    if staged.returncode != 0:
        return []
    staged_files = [line.strip() for line in staged.stdout.splitlines() if line.strip()]
    # why: git commit rejects a directory pathspec when all files inside it were excluded and untracked.
    matched_dirs = [path for path in existing_paths if any(f.startswith(f"{path}/") for f in staged_files)]
    return [*matched_dirs, _EXCLUDED_FAILURE_MODES_PATHSPEC] if matched_dirs else []


def _run_promoted_commit(context: FlowContext, repo_dir: str, commit_pathspecs: list[str]) -> None:
    commit_res = run_git(
        [
            "commit",
            "-m",
            "chore(calibration): record stage 5 promoted knowledge and wisdom",
            "--",
            *commit_pathspecs,
        ],
        cwd=repo_dir,
        env=calibration_commit_env(),
        check=False,
    )
    if commit_res.returncode == 0:
        return
    combined_output = (commit_res.stdout + " " + commit_res.stderr).lower()
    if "nothing to commit" not in combined_output:
        detail = redact_agent_secrets(commit_res.stderr.strip())
        msg = f"Warning: committing Stage 5 promoted knowledge/wisdom artifacts failed: {detail}"
        logger.warning(msg)
        context.log(msg)


def _remove_stage5_untracked_failure_modes(context: FlowContext, repo_dir: str) -> None:
    if not os.path.isdir(os.path.join(repo_dir, FAILURE_MODES_DIR)):
        return
    status_res = run_git(
        ["status", "--porcelain", "--untracked-files=all", "--", FAILURE_MODES_DIR],
        cwd=repo_dir,
        check=False,
    )
    if status_res.returncode != 0:
        return
    removed = remove_untracked_failure_mode_leftovers(repo_dir, status_res.stdout)
    if removed:
        context.log(f"Stage 5 removed {len(removed)} untracked failure-mode leftover file(s) from worktree.")


def _commit_stage5_promoted_artifacts(context: FlowContext, repo_dir: str, promoted_count: int = 0) -> None:
    branch = context.calibrated_branch
    if not branch:
        return
    try:
        head = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, check=False)
        if head.returncode != 0 or head.stdout.strip() != branch:
            context.log(
                f"Stage 5 promoted knowledge/wisdom artifacts left uncommitted: "
                f"HEAD is not the calibrated branch '{branch}'."
            )
            return
        _remove_stage5_untracked_failure_modes(context, repo_dir)
        existing_paths = [p for p in _CANDIDATE_DIRS if os.path.exists(os.path.join(repo_dir, p))]
        if not existing_paths:
            return
        stage_pathspecs = [*existing_paths, _EXCLUDED_FAILURE_MODES_PATHSPEC]
        run_git(["add", "--", *stage_pathspecs], cwd=repo_dir, check=False)
        status_res = run_git(["status", "--porcelain", "--", *stage_pathspecs], cwd=repo_dir, check=False)
        if status_res.returncode != 0:
            return
        if not status_res.stdout.strip():
            # why: this also runs after calibrations that promoted nothing, to commit an earlier failed flow's files
            if promoted_count > 0:
                context.log("Stage 5 promoted knowledge/wisdom artifacts unchanged: zero modifications to commit.")
            return
        commit_pathspecs = _staged_commit_pathspecs(repo_dir, existing_paths)
        if not commit_pathspecs:
            return
        _run_promoted_commit(context, repo_dir, commit_pathspecs)
    except Exception as e:
        msg = f"Warning: committing Stage 5 promoted knowledge/wisdom artifacts failed: {redact_agent_secrets(str(e))}"
        logger.warning(msg)
        context.log(msg)
