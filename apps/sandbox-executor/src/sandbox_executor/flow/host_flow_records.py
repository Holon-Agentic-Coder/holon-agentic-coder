from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from typing import Any

from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.target_sync_result import SyncResult
from sandbox_executor.flow.trusted_widenings import (
    _DIR_MODE,
    _LOOSE_MODE_BITS,
    _TRUSTED_STATE_DIR,
    _mounted_roots,
    _owner_only_state_dir,
    _refuse_mounted_location,
    _TrustedStateLocationError,
    _write_atomically,
)
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.plan_paths import bare_branch

_logger = logging.getLogger(__name__)

_RECORD_VERSION = 1
# why: replace references, grafts, a shallow file and the commit graph are agent-writable and can hide a change
_UNREPLACED = ("--no-replace-objects", "-c", "advice.graftFileDeprecated=false", "-c", "core.commitGraph=false")
_STORED_HISTORY: dict[str, str] = {"GIT_GRAFT_FILE": os.devnull, "GIT_SHALLOW_FILE": os.devnull}
_COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_COMMANDS_LISTING_CHANGES = ("diff", "diff-tree", "log")
# why: the system limits the length of a command line, and a shallow file can list any number of commits
_COMMITS_PER_COMMAND = 1000
_SPARSE = ("-c", "core.sparseCheckout=true", "-c", "core.sparseCheckoutCone=false", "-c", "core.hooksPath=/dev/null")


class _HostRecordError(RuntimeError):
    pass


@dataclass(frozen=True)
class _RecordKind:
    subdir: str
    label: str
    subject_field: str
    listed_field: str


_SPLIT = _RecordKind("flow-splits", "the record of the split of plan branch", "plan_branch", "intent_branches")
_MERGE = _RecordKind("flow-merges", "the record of the merge commit", "merge_commit", "resolved_paths")


def _cause(exc: Exception) -> str:
    if isinstance(exc, _TrustedStateLocationError):
        return "the directory of the host records is not outside every mounted path and owner-only"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    if isinstance(exc, GitCommandError):
        return f"git ended with exit code {exc.returncode}"
    return "it holds no valid JSON"


def _owner_only_record_dir(worktree: str, subdir: str) -> str:
    record_dir = os.path.join(_owner_only_state_dir(worktree), subdir)
    _refuse_mounted_location(record_dir, _mounted_roots(worktree))
    os.makedirs(record_dir, mode=_DIR_MODE, exist_ok=True)
    if stat.S_IMODE(os.stat(record_dir).st_mode) != _DIR_MODE:
        os.chmod(record_dir, _DIR_MODE)
    return record_dir


@dataclass(frozen=True)
class _HostRecord:
    worktree: str
    kind: _RecordKind
    subject: str
    file_name: str

    def _failure(self, action: str, cause: str) -> _HostRecordError:
        record = f"{self.kind.label} '{self.subject}'"
        return _HostRecordError(f"{record} cannot be {action}: {cause}")

    def write(self, listed: Iterable[str]) -> None:
        data = {
            "version": _RECORD_VERSION,
            self.kind.subject_field: self.subject,
            self.kind.listed_field: list(listed),
            "recorded_at": utc_now_z(),
        }
        try:
            record_dir = _owner_only_record_dir(self.worktree, self.kind.subdir)
            _write_atomically(os.path.join(record_dir, self.file_name), data)
        except (_TrustedStateLocationError, OSError) as exc:
            raise self._failure("written", _cause(exc)) from exc

    def read(self) -> tuple[str, ...] | None:
        record_dir = os.path.join(os.path.expanduser(_TRUSTED_STATE_DIR), self.kind.subdir)
        record_file = os.path.join(record_dir, self.file_name)
        try:
            file_mode = os.lstat(record_file).st_mode
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise self._failure("read", _cause(exc)) from exc
        try:
            _refuse_mounted_location(record_dir, _mounted_roots(self.worktree))
            self._refuse_open_modes(file_mode, os.stat(record_dir).st_mode)
            with open(record_file, encoding="utf-8") as handle:
                return self._listed_in(json.load(handle))
        except (_TrustedStateLocationError, OSError, ValueError) as exc:
            raise self._failure("read", _cause(exc)) from exc

    def _refuse_open_modes(self, file_mode: int, dir_mode: int) -> None:
        if not stat.S_ISREG(file_mode):
            raise self._failure("read", "it is no regular file")
        if (file_mode | dir_mode) & _LOOSE_MODE_BITS:
            raise self._failure("read", "group or other permission bits are set on it or its directory")

    def _listed_in(self, data: Any) -> tuple[str, ...]:
        if not isinstance(data, dict):
            raise self._failure("read", "it holds no JSON object")
        version, listed = data.get("version"), data.get(self.kind.listed_field)
        if type(version) is not int or version != _RECORD_VERSION:
            raise self._failure("read", f"its version is not {_RECORD_VERSION}")
        if data.get(self.kind.subject_field) != self.subject:
            raise self._failure("read", f"its {self.kind.subject_field} is another one")
        if not isinstance(listed, list) or not all(isinstance(entry, str) and entry for entry in listed):
            raise self._failure("read", f"its {self.kind.listed_field} is no list of non-empty texts")
        return tuple(listed)


def _split_record(worktree: str, plan_branch: str) -> _HostRecord:
    plan = bare_branch(plan_branch)
    key = f"{os.path.realpath(worktree)}\0{plan}"
    return _HostRecord(worktree, _SPLIT, plan, hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")


def _merge_record(worktree: str, merge_commit: str) -> _HostRecord:
    file_name = f"{merge_commit}.json"
    return _HostRecord(worktree, _MERGE, merge_commit, file_name)


def _stored_parents(worktree: str, commit: str) -> list[str]:
    # why: a commit message can hold bytes that are no UTF-8, so only the parent ids are read
    stored = _run_unforged_git(worktree, ["rev-parse", f"{commit}^@"], check=False)
    return stored.stdout.split() if stored.returncode == 0 else []


def _shallow_commits(repo_dir: str) -> list[str]:
    located = run_git(["rev-parse", "--path-format=absolute", "--git-path", "shallow"], cwd=repo_dir, check=False)
    shallow_file = Path(located.stdout.strip())
    try:
        listed = shallow_file.read_text(encoding="utf-8", errors="replace") if shallow_file.is_file() else ""
    except OSError:
        return []
    return [line for line in listed.splitlines() if _COMMIT_ID.fullmatch(line)]


def _existing_commits(repo_dir: str, commits: Iterable[str]) -> dict[str, list[str]]:
    existing: dict[str, list[str]] = {}
    for batch in batched(commits, _COMMITS_PER_COMMAND, strict=False):
        args = [*_UNREPLACED, "rev-list", "--no-walk", "--ignore-missing", "--parents", *batch]
        listed = run_git(args, cwd=repo_dir, check=False, env={**os.environ, **_STORED_HISTORY})
        # why: a damaged object ends the listing early, and the commits after it must not count as absent
        if listed.returncode != 0:
            existing |= {commit: [] for commit in batch}
        else:
            existing |= {commit: parents for commit, *parents in map(str.split, listed.stdout.splitlines())}
    return existing


@dataclass(frozen=True)
class _CutParents:
    present: list[str]
    absent: list[str]


def _cut_commits(repo_dir: str) -> dict[str, _CutParents]:
    stored = _existing_commits(repo_dir, _shallow_commits(repo_dir))
    existing = _existing_commits(repo_dir, {parent for parents in stored.values() for parent in parents})
    cuts = {
        commit: _CutParents([p for p in parents if p in existing], [p for p in parents if p not in existing])
        for commit, parents in stored.items()
    }
    return {commit: cut for commit, cut in cuts.items() if cut.absent}


@contextmanager
def _stored_history(repo_dir: str) -> Generator[dict[str, str]]:
    cuts = _cut_commits(repo_dir)
    if not cuts:
        yield _STORED_HISTORY
        return
    # why: git fails on the parents a shallow clone lacks, and a shallow entry would hide the present ones as well
    with tempfile.NamedTemporaryFile("w", encoding="utf-8") as grafts:
        grafts.writelines(f"{' '.join([commit, *cut.present])}\n" for commit, cut in cuts.items())
        grafts.flush()
        yield {**_STORED_HISTORY, "GIT_GRAFT_FILE": grafts.name}


def _run_unforged_git(repo_dir: str, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    command, *rest = args
    # why: a submodule.<name>.ignore setting hides a gitlink, and it yields to this option but not to a -c setting
    all_gitlinks = ["--ignore-submodules=none"] if command in _COMMANDS_LISTING_CHANGES else []
    with _stored_history(repo_dir) as history:
        unforged = {**os.environ, **history, "GIT_LITERAL_PATHSPECS": "1"}
        return run_git([*_UNREPLACED, command, *all_gitlinks, *rest], cwd=repo_dir, check=check, env=unforged)


def _absent_parents(repo_dir: str, tips: list[str]) -> set[str]:
    cuts = _cut_commits(repo_dir)
    if not cuts:
        return set()
    walked = _run_unforged_git(repo_dir, ["rev-list", *tips, "--"], check=False)
    reached = cuts.keys() & walked.stdout.split() if walked.returncode == 0 else cuts.keys()
    return {parent for commit in reached for parent in cuts[commit].absent}


def _fetch_from_origin(repo_dir: str, commits: Iterable[str]) -> str:
    try:
        for batch in batched(commits, _COMMITS_PER_COMMAND, strict=False):
            fetched = run_git(["fetch", "--no-tags", "--", "origin", *batch], cwd=repo_dir, check=False, timeout=300)
            if fetched.returncode != 0:
                return (fetched.stderr or "").strip()
    except TimeoutError as exc:
        return str(exc)
    return ""


def _restore_cut_history(repo_dir: str, subject: str, tips: list[str]) -> None:
    requested: set[str] = set()
    failure = ""
    # why: a shallow file and a deleted commit are agent-writable, and a cut can hide a change or forge a merge base
    while absent := _absent_parents(repo_dir, tips):
        if refused := sorted(absent & requested):
            detail = (
                f"the worktree lacks {len(refused)} commit(s) of the history, the first is {refused[0]}, and they "
                f"cannot be fetched, so its changed files cannot be told: {failure or 'origin did not send them'}"
            )
            raise HostRemoteError("fetch", subject, "origin", detail)
        failure = _fetch_from_origin(repo_dir, sorted(absent))
        requested |= absent


@contextmanager
def _scratch_repository(repo_dir: str) -> Generator[str]:
    objects = run_git(["rev-parse", "--path-format=absolute", "--git-path", "objects"], cwd=repo_dir).stdout.strip()
    # why: merge drivers and attributes of the repository are agent-writable and could forge an automatic merge
    with tempfile.TemporaryDirectory() as scratch:
        run_git(["init", "-q", "--bare", "--template=", scratch], cwd=repo_dir)
        Path(scratch, "shallow").write_text("".join(f"{commit}\n" for commit in _shallow_commits(repo_dir)))
        for name, content in (("objects/info/alternates", objects), ("info/sparse-checkout", ".gitattributes")):
            Path(scratch, name).parent.mkdir(exist_ok=True)
            Path(scratch, name).write_text(f"{content}\n", encoding="utf-8")
        yield scratch


def _automatic_merge(
    scratch: str, parents: list[str], attributes_of: str | None = None, config: Iterable[str] = ()
) -> tuple[str, set[str]] | None:
    merging_in = tempfile.mkdtemp(dir=scratch) if attributes_of else scratch
    if attributes_of:
        # why: git before 2.41 takes the attributes of a commit from a work tree only
        adding = [*_SPARSE, "worktree", "add", "-q", "--detach", merging_in, attributes_of]
        if _run_unforged_git(scratch, adding, check=False).returncode != 0:
            return None
    merging = [*config, "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", *parents]
    merged = _run_unforged_git(merging_in, merging, check=False)
    # why: merge-tree exits 1 for a merge with conflicts, and any other failure leaves no tree
    if merged.returncode not in (0, 1):
        return None
    tree, *conflicted = [entry for entry in merged.stdout.split("\0") if entry]
    return tree, set(conflicted)


def _renames_between(scratch: str, old: str, new: str) -> list[tuple[str, str]]:
    shown = ["diff-tree", "-r", "-z", "--find-renames", "-l0", "--diff-filter=R", "--name-status", old, new, "--"]
    fields = _run_unforged_git(scratch, shown).stdout.split("\0")
    return list(zip(fields[1::3], fields[2::3], strict=False))


def _common_base(scratch: str, merge_bases: list[str]) -> tuple[str, set[str]] | None:
    identity = ["-c", "user.name=holon", "-c", "user.email=holon@localhost"]
    common, *others = merge_bases
    conflicted: set[str] = set()
    for base in others:
        # why: git follows no directory renames when it merges merge bases
        if (merged := _automatic_merge(scratch, [common, base], config=["-c", "merge.directoryRenames=false"])) is None:
            return None
        tree, in_conflict = merged
        conflicted |= in_conflict | {new for old, new in _renames_between(scratch, common, tree) if old in conflicted}
        joined = [*identity, "commit-tree", tree, "-p", common, "-p", base, "-m", "common base"]
        common = _run_unforged_git(scratch, joined).stdout.strip()
    return common, conflicted


def _log_unrecorded(merge_commit: str, exc: Exception) -> None:
    reason = str(exc) if isinstance(exc, (_HostRecordError, HostRemoteError)) else _cause(exc)
    _logger.warning("The files resolved in merge commit %s count as edits: %s", merge_commit, reason)


def _confirmed_conflicts(worktree: str, result: SyncResult, parents: list[str], adopted: bool) -> set[str]:
    merge_commit, resolved = result.head_after, {path for path, _conflict_class, _tier in result.resolutions}
    try:
        _restore_cut_history(worktree, merge_commit, parents)
        # why: the index of the worktree is agent-writable, so an unmerged entry in it does not prove a conflict
        with _scratch_repository(worktree) as scratch:
            bases = _run_unforged_git(scratch, ["merge-base", "--all", *parents]).stdout.split()
            # why: git takes the attributes of the first parent, but the flow could forge a conflict with its own ones
            sources = [parents[0], *bases] if adopted else [None, parents[1]]
            merges = [_automatic_merge(scratch, parents, attributes_of) for attributes_of in sources]
    except (HostRemoteError, GitCommandError, OSError) as exc:
        _log_unrecorded(merge_commit, exc)
        return set()
    told = all(merges) if adopted else any(merges)
    found = [merged[1] if merged else set() for merged in merges]
    conflicts = set.intersection(*found) if adopted else set.union(*found)
    if (unconfirmed := sorted(resolved - conflicts)) or not told:
        cause = f"an automatic merge of its parents {'shows no conflict in them' if told else 'gave no result'}"
        named = ", ".join(unconfirmed) or "The files resolved"
        _logger.warning("%s in merge commit %s count as edits: %s", named, merge_commit, cause)
    # why: a conflict staged before the interruption is no longer unmerged, so no resolution names it
    return conflicts if adopted else resolved & conflicts


def _record_resolved_merge(worktree: str, result: SyncResult, adopted: bool = False) -> None:
    needs_merging = adopted or bool(result.resolutions)
    # why: a sync that made no commit leaves the head on a merge that is not the host's
    if not (needs_merging or result.resolver_test_edits) or result.head_after in ("", result.head_before):
        return
    try:
        parents = _stored_parents(worktree, result.head_after)
        # why: a blocked sync commits only its ledger row, and that commit is no merge of the target
        if len(parents) != 2 or parents[1] != result.target_sha:
            return
        confirmed = _confirmed_conflicts(worktree, result, parents, adopted) if needs_merging else set()
        if listed := sorted(confirmed | set(result.resolver_test_edits)):
            _merge_record(worktree, result.head_after).write(listed)
    except (_HostRecordError, GitCommandError, OSError) as exc:
        _log_unrecorded(result.head_after, exc)
