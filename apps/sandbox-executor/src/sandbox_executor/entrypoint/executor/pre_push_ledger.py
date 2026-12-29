from __future__ import annotations

import functools

import sandbox_executor.entrypoint.executor.seams as seams
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger.index_merge import LedgerGit, resolve_ledger_conflicts, unmerged_paths
from sandbox_executor.merge_commit_guard import resumed_merge, verify_merge_commit
from sandbox_executor.redaction import redact_agent_secrets


def executor_ledger_git(repo_dir: str) -> LedgerGit:
    # why: the merge function runs git itself, so it gets the environment and trust option the seam gives each command
    trusted = ("-c", f"safe.directory={repo_dir}") if seams._is_safe_directory(repo_dir) else ()
    return LedgerGit(options=trusted, env=seams._get_clean_git_env())


def commit_merged_ledgers(
    repo: GitRepository, repo_dir: str, target_ref: str, ledger_conflicts: list[str]
) -> tuple[bool, str]:
    git = executor_ledger_git(repo_dir)
    resolve_ledger_conflicts(repo_dir, ledger_conflicts, git)
    remaining = unmerged_paths(repo_dir, git)
    if remaining:
        return False, f"Unmerged paths remain after ledger reconciliation: {' '.join(remaining)}"
    guarded_git = functools.partial(repo.run, check=False)
    record = resumed_merge(guarded_git)
    commit = repo.commit(f"chore(ledger): reconcile concurrent ledger updates with {target_ref}", check=False)
    ending = verify_merge_commit(guarded_git, record)
    if not ending.landed:
        git_text = redact_agent_secrets((commit.stderr or commit.stdout or "").strip()) if commit.returncode else ""
        detail = f"{git_text} {ending.message}" if git_text else ending.message
        return False, f"The commit of the ledger merge with {target_ref} is not on the branch. {detail}"
    return True, f"Successfully reconciled ledger conflicts and committed merge with {target_ref}"
