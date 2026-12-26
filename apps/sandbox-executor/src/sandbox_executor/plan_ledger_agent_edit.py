from __future__ import annotations

import json
import operator
import os
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from functools import reduce

from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL, pending_rel_dir

PLAN_LEDGER_NAME = "plans.jsonl"
CANONICAL_PLAN_LEDGER = f"{LEDGER_DIR_REL}/{PLAN_LEDGER_NAME}"
PENDING_PLAN_LEDGER_DIR = pending_rel_dir(PLAN_LEDGER_NAME)
PLAN_LEDGER_LOCATIONS = (CANONICAL_PLAN_LEDGER, PENDING_PLAN_LEDGER_DIR)
PLAN_LEDGER_AGENT_EDIT = "plan_ledger_agent_edit"
PUBLISHED_REMOTE = "origin"
PUBLISHED_TIPS_ARGS = ["ls-remote", "--heads", "--", PUBLISHED_REMOTE]


def plan_ledger_rows(*texts: str) -> Counter[str]:
    rows: Counter[str] = Counter()
    for text in texts:
        rows.update(line.strip() for line in text.splitlines() if line.strip())
    return rows


def plan_ledger_row_edits(before_text: str, after_text: str) -> bool:
    return plan_ledger_rows(before_text) != plan_ledger_rows(after_text)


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


def _rows_at(repo_dir: str, commit: str, paths: list[str]) -> Counter[str]:
    texts = [_git_text(repo_dir, f"{commit}:{path}") for path in paths]
    return plan_ledger_rows(*texts)


def _parents(repo_dir: str, commit: str) -> list[str] | None:
    line = _git_lines(repo_dir, ["rev-list", "--parents", "-n", "1", commit, "--"])
    return line[0].split()[1:] if line else None


def published_tips_of(listing: subprocess.CompletedProcess[str]) -> list[str] | None:
    if listing.returncode != 0 or not isinstance(listing.stdout, str):
        return None
    return sorted({fields[0] for line in listing.stdout.splitlines() if (fields := line.split())})


def _published_tips(repo_dir: str) -> list[str] | None:
    # why: an agent can write any local refs/heads or refs/remotes ref, so only tips origin itself reports are trusted
    try:
        res = run_git(PUBLISHED_TIPS_ARGS, cwd=repo_dir, check=False)
    except TimeoutError:
        return None
    return published_tips_of(res)


class _Published:
    def __init__(
        self, repo_dir: str, tips: list[str] | None = None, list_tips: Callable[[str], list[str] | None] | None = None
    ) -> None:
        self._repo_dir = repo_dir
        self._tips = tips
        self._listed = tips is not None
        self._list_tips = list_tips or _published_tips

    @property
    def unreachable(self) -> bool:
        return self._listed and self._tips is None

    def __call__(self, commit: str) -> bool:
        if not self._listed:
            self._tips, self._listed = self._list_tips(self._repo_dir), True
        if not self._tips:
            return False
        # why: --ignore-missing skips unfetched origin tips, so a commit only they hold is conservatively refused
        found = _git_lines(self._repo_dir, ["rev-list", "--ignore-missing", "-n", "1", commit, "--not", *self._tips])
        return found == []


def _paths_changed_by(repo_dir: str, parent: str | None, commit: str) -> list[str] | None:
    if parent is None:
        return _git_lines(repo_dir, ["ls-tree", "-r", "--name-only", commit, "--", *PLAN_LEDGER_LOCATIONS])
    return _git_lines(repo_dir, ["diff", "--name-only", "--no-renames", parent, commit, "--", *PLAN_LEDGER_LOCATIONS])


def _published_side_rows(
    repo_dir: str, sides: list[str], paths: list[str], published: _Published
) -> tuple[Counter[str], Counter[str]] | None:
    # why: a merge brings in rows only from a side already on origin; an unpublished side is checked like a commit
    if not sides or not all(published(side) for side in sides):
        return None
    side_rows = [_rows_at(repo_dir, side, paths) for side in sides]
    return reduce(operator.or_, side_rows), reduce(operator.and_, side_rows)


def _commit_row_edits(repo_dir: str, commit: str, published: _Published) -> list[str] | None:
    parents = _parents(repo_dir, commit)
    if parents is None:
        return None
    first = parents[0] if parents else None
    paths = _paths_changed_by(repo_dir, first, commit)
    if not paths:
        return paths
    before = _rows_at(repo_dir, first, paths) if first else Counter()
    after = _rows_at(repo_dir, commit, paths)
    sides = _published_side_rows(repo_dir, parents[1:], paths, published)
    if sides is None:
        return paths if after != before else []
    merged_in, kept_by_all = sides
    return paths if (after - (before | merged_in)) or ((before & kept_by_all) - after) else []


def _commits_refusal(repo_dir: str, commits: list[str] | None, published: _Published) -> str | None:
    if commits is None:
        # why: an unreadable range could hide a forged row, so it is refused like an edit
        return f"{PLAN_LEDGER_AGENT_EDIT}: could not list the commits to check"
    edited: dict[str, None] = {}
    for commit in commits:
        paths = _commit_row_edits(repo_dir, commit, published)
        if paths is None:
            return f"{PLAN_LEDGER_AGENT_EDIT}: could not inspect commit {commit[:12]}"
        edited.update(dict.fromkeys(paths))
    return _refusal(list(edited))


def range_plan_ledger_refusal(repo_dir: str, base: str, head: str) -> str | None:
    commits = _git_lines(repo_dir, ["rev-list", "--first-parent", "--reverse", f"{base}..{head}", "--"])
    return _commits_refusal(repo_dir, commits, _Published(repo_dir))


def unpublished_plan_ledger_refusal(repo_dir: str, source: str, tips: list[str]) -> str | None:
    revisions = [source, "--not", *tips, "--"]
    commits = _git_lines(repo_dir, ["rev-list", "--ignore-missing", "--first-parent", "--reverse", *revisions])
    return _commits_refusal(repo_dir, commits, _Published(repo_dir, tips))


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


def _worktree_plan_ledger_files(repo_dir: str) -> list[str]:
    files = [CANONICAL_PLAN_LEDGER] if os.path.isfile(os.path.join(repo_dir, CANONICAL_PLAN_LEDGER)) else []
    for root, _dirs, names in os.walk(os.path.join(repo_dir, PENDING_PLAN_LEDGER_DIR)):
        files.extend(os.path.relpath(os.path.join(root, name), repo_dir).replace(os.sep, "/") for name in names)
    return sorted(files)


def plan_ledger_texts(repo_dir: str) -> dict[str, str]:
    return {path: _worktree_text(repo_dir, path) for path in _worktree_plan_ledger_files(repo_dir)}


def plan_ledger_texts_edited(before: dict[str, str], after: dict[str, str]) -> bool:
    paths = {*before, *after}
    return any(plan_ledger_row_edits(before.get(path, ""), after.get(path, "")) for path in paths)


def restore_plan_ledger_texts(repo_dir: str, before: dict[str, str]) -> None:
    for path in _worktree_plan_ledger_files(repo_dir):
        if path not in before:
            os.remove(os.path.join(repo_dir, path))
    for path, text in before.items():
        target = os.path.join(repo_dir, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(text)


@dataclass(frozen=True)
class _PlanLedgerSnapshot:
    head: str
    index: bytes
    worktree: dict[str, str]


@dataclass(frozen=True)
class _PlanLedgerTexts:
    committed: dict[str, str]
    staged: dict[str, str]
    worktree: dict[str, str]

    def uncommitted(self) -> dict[str, tuple[str | None, str | None]]:
        paths = {*self.staged, *self.worktree, *self.committed}
        states = {path: (self.staged.get(path), self.worktree.get(path)) for path in paths}
        return {path: state for path, state in states.items() if state != (self.committed.get(path),) * 2}


def _index_texts(repo_dir: str, index: bytes) -> dict[str, str]:
    with tempfile.NamedTemporaryFile(prefix="holon-plans-index-", delete=False) as handle:
        handle.write(index)
    env = {**os.environ, "GIT_INDEX_FILE": handle.name}
    try:
        listed = run_git(["ls-files", "--cached", "--", *PLAN_LEDGER_LOCATIONS], cwd=repo_dir, check=False, env=env)
        paths = [line for line in (listed.stdout or "").splitlines() if line.strip()]
        shown = {path: run_git(["show", f":{path}"], cwd=repo_dir, check=False, env=env) for path in paths}
    finally:
        os.remove(handle.name)
    return {path: result.stdout or "" for path, result in shown.items() if result.returncode == 0}


def _ledger_texts(repo_dir: str, snapshot: _PlanLedgerSnapshot) -> _PlanLedgerTexts:
    listed = run_git(
        ["ls-tree", "-r", "--name-only", snapshot.head, "--", *PLAN_LEDGER_LOCATIONS], cwd=repo_dir, check=False
    )
    paths = [line for line in (listed.stdout or "").splitlines() if line.strip()] if snapshot.head else []
    committed = {path: _git_text(repo_dir, f"{snapshot.head}:{path}") for path in paths}
    return _PlanLedgerTexts(committed, _index_texts(repo_dir, snapshot.index), snapshot.worktree)


def _delta_rows(texts: _PlanLedgerTexts) -> Counter[str]:
    rows: Counter[str] = Counter()
    for path, states in sorted(texts.uncommitted().items()):
        for state in states:
            change = plan_ledger_rows(state or "")
            change.subtract(plan_ledger_rows(texts.committed.get(path, "")))
            rows.update({f"{path}\0{line}": count for line, count in change.items() if count})
    return rows


def _row_identity(line: str) -> tuple[str, str]:
    try:
        row = json.loads(line)
    except ValueError:
        row = None
    if not isinstance(row, dict):
        return "an unparseable row", "?"
    return str(row.get("plan_id") or "a row without plan_id"), str(row.get("ledger_revision") or 1)


def _plan_ledger_difference(before: _PlanLedgerTexts, after: _PlanLedgerTexts) -> str | None:
    before_rows, after_rows = _delta_rows(before), _delta_rows(after)
    added = [key.split("\0", 1)[1] for key in sorted(after_rows - before_rows)]
    removed = [key.split("\0", 1)[1] for key in sorted(before_rows - after_rows)]
    if not added and not removed:
        return None
    identity = _row_identity((added or removed)[0])
    edited_both_ways = identity in {_row_identity(line) for line in added} & {_row_identity(line) for line in removed}
    kind = "changed" if edited_both_ways else ("added" if added else "removed")
    return f"{identity[0]} revision {identity[1]} ({kind})"


def _write_index_entry(repo_dir: str, path: str, text: str) -> None:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".jsonl", delete=False) as handle:
        handle.write(text)
    try:
        blob = run_git(["hash-object", "-w", "--", handle.name], cwd=repo_dir).stdout.strip()
    finally:
        os.remove(handle.name)
    run_git(["update-index", "--add", "--cacheinfo", f"100644,{blob},{path}"], cwd=repo_dir)


def _with_pending(committed: dict[str, str], pending: dict[str, str | None]) -> dict[str, str]:
    target = dict(committed)
    for path, text in pending.items():
        if text is None:
            target.pop(path, None)
        else:
            target[path] = text
    return target


def _restore_plan_ledger(
    repo_dir: str, pending: dict[str, tuple[str | None, str | None]], current: _PlanLedgerTexts
) -> None:
    staged = _with_pending(current.committed, {path: state[0] for path, state in pending.items()})
    for path in set(current.staged) - set(staged):
        run_git(["update-index", "--force-remove", "--", path], cwd=repo_dir)
    for path, text in staged.items():
        if current.staged.get(path) != text:
            _write_index_entry(repo_dir, path, text)
    restore_plan_ledger_texts(repo_dir, _with_pending(current.committed, {p: s[1] for p, s in pending.items()}))
