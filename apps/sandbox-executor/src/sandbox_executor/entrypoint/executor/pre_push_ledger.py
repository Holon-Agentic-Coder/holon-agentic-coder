from __future__ import annotations

import sandbox_executor.entrypoint.executor.seams as seams
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger.index_merge import LedgerGit, resolve_ledger_conflicts, unmerged_paths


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
    repo.commit(f"chore(ledger): reconcile concurrent ledger updates with {target_ref}", check=True)
    return True, f"Successfully reconciled ledger conflicts and committed merge with {target_ref}"
