from __future__ import annotations

from sandbox_executor.git import run_git

# why: ledger rows, plans with their calibration reports and execution notes are bookkeeping the suite never reads,
# why: so a commit that touches only these paths keeps the code state; every other path is a new code state.
LEDGER_PLAN_EXECUTION_PREFIXES = ("holon-knowledge/ledger/", "plans/", "executions/")


def git_head(repo_dir: str) -> str:
    res = run_git(["rev-parse", "HEAD"], cwd=repo_dir, check=False)
    return res.stdout.strip() if res.returncode == 0 else ""


def same_code_state(repo_dir: str, measured: str, head: str) -> bool:
    if not measured or not head:
        return False
    if measured == head:
        return True
    changed = run_git(["diff", "--name-only", "--no-renames", "-z", measured, head], cwd=repo_dir, check=False)
    if changed.returncode != 0:
        return False
    return all(path.startswith(LEDGER_PLAN_EXECUTION_PREFIXES) for path in changed.stdout.split("\0") if path)
