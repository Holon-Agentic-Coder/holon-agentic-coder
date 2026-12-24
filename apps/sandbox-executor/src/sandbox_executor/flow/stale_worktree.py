from __future__ import annotations

import enum
import itertools
import os
from dataclasses import dataclass

from sandbox_executor.flow.ledger_interleave import LEDGER_DIR_PREFIX
from sandbox_executor.flow.target_sync_merge import merge_in_progress
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.redaction import redact_agent_secrets

_MAX_LOOKBACK = 32
_LISTED_PATHS = 10
_GIT_FAILURES = (GitCommandError, TimeoutError, OSError)
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})


class _StaleStatus(enum.Enum):
    CLEAN = "clean"
    RECOVERED = "recovered"
    WOULD_RECOVER = "would_recover"
    REFUSED = "refused"


@dataclass(frozen=True)
class _StaleWorktreeVerdict:
    status: _StaleStatus
    base_sha: str = ""
    paths: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class _StaleProbe:
    worktree: str
    branch: str

    def output(self, *args: str) -> str:
        return run_git(["--literal-pathspecs", *args], cwd=self.worktree).stdout

    def paths(self, *args: str) -> tuple[str, ...]:
        return tuple(path for path in self.output(*args).split("\0") if path)


def _refused(reason: str, paths: tuple[str, ...] = ()) -> _StaleWorktreeVerdict:
    return _StaleWorktreeVerdict(_StaleStatus.REFUSED, paths=paths, reason=reason)


def _listed(paths: tuple[str, ...] | list[str]) -> str:
    shown = ", ".join(paths[:_LISTED_PATHS])
    return shown if len(paths) <= _LISTED_PATHS else f"{shown} and {len(paths) - _LISTED_PATHS} more"


def _preconditions_refusal(probe: _StaleProbe) -> str | None:
    res = run_git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=probe.worktree, check=False)
    if (res.stdout or "").strip() != probe.branch:
        return f"the worktree is not on '{probe.branch}'"
    if merge_in_progress(probe.worktree):
        return "a merge is in progress"
    if probe.output("ls-files", "-u", "-z"):
        return "the index has unmerged paths"
    return None


def _index_entries(probe: _StaleProbe, paths: tuple[str, ...]) -> dict[str, tuple[str, str]]:
    entries: dict[str, tuple[str, str]] = {}
    for record in probe.paths("ls-files", "-s", "-z", "--", *paths):
        meta, _, path = record.partition("\t")
        mode, blob, _stage = meta.split(" ")
        entries[path] = (mode, blob)
    return {path: entry for path, entry in entries.items() if path in paths}


def _tree_entries(probe: _StaleProbe, commit: str, paths: tuple[str, ...]) -> dict[str, tuple[str, str]]:
    entries: dict[str, tuple[str, str]] = {}
    for record in probe.paths("ls-tree", "-r", "-z", commit, "--", *paths):
        meta, _, path = record.partition("\t")
        mode, _type, blob = meta.split(" ")
        entries[path] = (mode, blob)
    return {path: entry for path, entry in entries.items() if path in paths}


def _commit_paths(probe: _StaleProbe, commit: str) -> frozenset[str]:
    return frozenset(probe.paths("diff", "--name-only", "-z", "--no-renames", f"{commit}^", commit, "--"))


def _is_ledger_only(paths: frozenset[str]) -> bool:
    return all(path.startswith(LEDGER_DIR_PREFIX) for path in paths)


def _candidate_matches(probe: _StaleProbe, candidate: str, staged: tuple[str, ...], changed_by_work: set[str]) -> bool:
    changed = frozenset(probe.paths("diff", "--name-only", "-z", "--no-renames", candidate, "HEAD", "--"))
    required = changed & changed_by_work
    if not required or not required <= set(staged) <= changed:
        return False
    return _tree_entries(probe, candidate, staged) == _index_entries(probe, staged)


# why: ledger-only commits land on top of a stale worktree too, so their paths may be staged but are not required
def _matching_base(probe: _StaleProbe, staged: tuple[str, ...]) -> str:
    walk = probe.output("rev-list", "--first-parent", f"--max-count={_MAX_LOOKBACK + 1}", "HEAD").split()
    changed_by_work: set[str] = set()
    for newer, candidate in itertools.pairwise(walk):
        commit_paths = _commit_paths(probe, newer)
        if not _is_ledger_only(commit_paths):
            changed_by_work.update(commit_paths)
        if _candidate_matches(probe, candidate, staged, changed_by_work):
            return candidate
    return ""


def _file_matches_blob(probe: _StaleProbe, path: str, entry: tuple[str, str]) -> bool:
    full = os.path.join(probe.worktree, path)
    if entry[0] not in _REGULAR_FILE_MODES or os.path.islink(full) or not os.path.isfile(full):
        return False
    return probe.output("hash-object", "--", path).strip() == entry[1]


def _paths_in_the_way(probe: _StaleProbe, staged: tuple[str, ...]) -> list[str]:
    head = _tree_entries(probe, "HEAD", staged)
    index = _index_entries(probe, staged)
    untracked = [p for p in staged if p in head and p not in index and os.path.lexists(os.path.join(probe.worktree, p))]
    changed = [p for p in staged if p in index and p not in head and not _file_matches_blob(probe, p, index[p])]
    return untracked + changed


def _prove_stale(probe: _StaleProbe) -> _StaleWorktreeVerdict:
    refusal = _preconditions_refusal(probe)
    if refusal:
        return _refused(refusal)
    staged = probe.paths("diff", "--cached", "--name-only", "-z", "--no-renames", "HEAD", "--")
    if not staged:
        return _StaleWorktreeVerdict(_StaleStatus.CLEAN)
    edited = probe.paths("diff", "--name-only", "-z", "--no-renames", "--")
    if edited:
        return _refused(f"paths edited after staging: {_listed(edited)}", staged)
    base = _matching_base(probe, staged)
    if not base:
        return _refused(
            f"staged changes are not the content of any of the last {_MAX_LOOKBACK} commits of '{probe.branch}': "
            f"{_listed(staged)}",
            staged,
        )
    blocked = _paths_in_the_way(probe, staged)
    if blocked:
        return _refused(f"files in the way of the branch head: {_listed(blocked)}", staged)
    return _StaleWorktreeVerdict(_StaleStatus.WOULD_RECOVER, base, staged)


# why: a path-limited unstage plus checkout touches only content proven equal to a commit of the branch, so no operator
# why: edit is lost; a hard reset or a clean on a flow worktree is forbidden
def _bring_paths_to_head(probe: _StaleProbe, proof: _StaleWorktreeVerdict) -> _StaleWorktreeVerdict:
    head = _tree_entries(probe, "HEAD", proof.paths)
    index = _index_entries(probe, proof.paths)
    probe.output("reset", "-q", "--", *proof.paths)
    restored = tuple(path for path in proof.paths if path in head)
    if restored:
        probe.output("checkout", "-q", "--", *restored)
    for path in (path for path in proof.paths if path not in head):
        if not _file_matches_blob(probe, path, index[path]):
            return _refused(f"'{path}' changed during recovery; it was left untracked", proof.paths)
        os.remove(os.path.join(probe.worktree, path))
    if probe.output("status", "--porcelain", "--untracked-files=no", "--", *proof.paths).strip():
        return _refused("the recovered paths still differ from the branch head", proof.paths)
    return _StaleWorktreeVerdict(_StaleStatus.RECOVERED, proof.base_sha, proof.paths)


def _bring_stale_worktree_to_head(worktree: str, branch: str, dry_run: bool) -> _StaleWorktreeVerdict:
    probe = _StaleProbe(worktree, branch)
    try:
        proof = _prove_stale(probe)
        if proof.status is not _StaleStatus.WOULD_RECOVER or dry_run:
            return proof
        return _bring_paths_to_head(probe, proof)
    except _GIT_FAILURES as exc:
        return _refused(redact_agent_secrets(str(exc)))
