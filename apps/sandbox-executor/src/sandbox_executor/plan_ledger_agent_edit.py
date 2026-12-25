from __future__ import annotations

import os
from collections import Counter

from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL, pending_rel_dir

PLAN_LEDGER_NAME = "plans.jsonl"
CANONICAL_PLAN_LEDGER = f"{LEDGER_DIR_REL}/{PLAN_LEDGER_NAME}"
PENDING_PLAN_LEDGER_DIR = pending_rel_dir(PLAN_LEDGER_NAME)
PLAN_LEDGER_LOCATIONS = (CANONICAL_PLAN_LEDGER, PENDING_PLAN_LEDGER_DIR)
PLAN_LEDGER_AGENT_EDIT = "plan_ledger_agent_edit"


def _row_counts(text: str) -> Counter[str]:
    return Counter(line.strip() for line in text.splitlines() if line.strip())


def plan_ledger_row_edits(before_text: str, after_text: str) -> bool:
    return _row_counts(before_text) != _row_counts(after_text)


def _git_lines(repo_dir: str, args: list[str]) -> list[str] | None:
    res = run_git(args, cwd=repo_dir, check=False)
    if res.returncode != 0 or not isinstance(res.stdout, str):
        return None
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def _git_text(repo_dir: str, object_name: str) -> str:
    res = run_git(["show", object_name], cwd=repo_dir, check=False)
    return res.stdout if res.returncode == 0 and isinstance(res.stdout, str) else ""


def _worktree_text(repo_dir: str, path: str) -> str:
    try:
        with open(os.path.join(repo_dir, path), encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def _refusal(edited: list[str]) -> str | None:
    if not edited:
        return None
    return f"{PLAN_LEDGER_AGENT_EDIT}: agent commit edits plans ledger rows in {', '.join(sorted(edited))}"


def plan_ledger_paths_between(repo_dir: str, base: str, head: str) -> list[str] | None:
    return _git_lines(repo_dir, ["diff", "--name-only", "--no-renames", base, head, "--", *PLAN_LEDGER_LOCATIONS])


def range_plan_ledger_refusal(repo_dir: str, base: str, head: str) -> str | None:
    paths = plan_ledger_paths_between(repo_dir, base, head)
    if paths is None:
        # why: an unreadable range could hide a forged row, so it is refused like an edit
        return f"{PLAN_LEDGER_AGENT_EDIT}: could not list plans ledger files changed since {base[:12]}"
    edited = [
        path
        for path in paths
        if plan_ledger_row_edits(_git_text(repo_dir, f"{base}:{path}"), _git_text(repo_dir, f"{head}:{path}"))
    ]
    return _refusal(edited)


def _staged_edits(repo_dir: str) -> list[str] | None:
    paths = _git_lines(
        repo_dir, ["diff", "--cached", "--name-only", "--no-renames", "HEAD", "--", *PLAN_LEDGER_LOCATIONS]
    )
    if paths is None:
        return None
    return [
        path
        for path in paths
        if plan_ledger_row_edits(_git_text(repo_dir, f"HEAD:{path}"), _git_text(repo_dir, f":{path}"))
    ]


def _canonical_worktree_edit(repo_dir: str) -> list[str] | None:
    changed = _git_lines(repo_dir, ["diff", "--name-only", "HEAD", "--", CANONICAL_PLAN_LEDGER])
    untracked = _git_lines(repo_dir, ["ls-files", "--others", "--exclude-standard", "--", CANONICAL_PLAN_LEDGER])
    if changed is None or untracked is None:
        return None
    if not changed and not untracked:
        return []
    before = _git_text(repo_dir, f"HEAD:{CANONICAL_PLAN_LEDGER}")
    after = _worktree_text(repo_dir, CANONICAL_PLAN_LEDGER)
    return [CANONICAL_PLAN_LEDGER] if plan_ledger_row_edits(before, after) else []


def worktree_plan_ledger_refusal(repo_dir: str) -> str | None:
    if not repo_dir or not os.path.exists(os.path.join(repo_dir, ".git")):
        return None
    staged = _staged_edits(repo_dir)
    canonical = _canonical_worktree_edit(repo_dir)
    if staged is None or canonical is None:
        # why: an unreadable index could hide a forged row, so it is refused like an edit
        return f"{PLAN_LEDGER_AGENT_EDIT}: could not inspect plans ledger changes in the worktree"
    return _refusal(list(dict.fromkeys([*staged, *canonical])))
