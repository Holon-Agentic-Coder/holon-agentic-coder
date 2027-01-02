from __future__ import annotations

import functools
import logging
import os
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from sandbox_executor.bounded_retry import BoundedRetry
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_agent_secrets

logger = logging.getLogger(__name__)

GitCommand = Callable[[list[str]], subprocess.CompletedProcess[str]]

RECORDED_HEAD_REF_PREFIX = "refs/holon/merge-record/head/"
MERGED_TIP_REF_PREFIX = "refs/holon/merge-record/tip/"
STRAY_COMMIT_REF_PREFIX = "refs/holon/merge-stray/"

_HEAD = ["rev-parse", "--verify", "HEAD"]
_MERGE_HEAD = ["rev-parse", "-q", "--verify", "MERGE_HEAD"]
_CHECKED_OUT_BRANCH = ["symbolic-ref", "--short", "-q", "HEAD"]

wait_between_attempts: Callable[[float], None] = time.sleep


class MergeGuardError(RuntimeError):
    pass


@dataclass(frozen=True)
class MergeRecord:
    branch: str
    head: str
    merged_tip: str


@dataclass(frozen=True)
class MergeStart:
    exit_code: int
    git_text: str
    in_progress: bool


@dataclass(frozen=True)
class MergeEnding:
    landed: bool
    unchanged: bool
    message: str


class _MergeNeverBegan(Exception):
    def __init__(self, start: MergeStart) -> None:
        super().__init__(start.git_text)
        self.start = start


class _PutBackFailed(Exception):
    pass


class _RecordNotRemoved(Exception):
    pass


def _git_text(process: subprocess.CompletedProcess[str]) -> str:
    text = (process.stderr or process.stdout or "").strip()
    return redact_agent_secrets(text)


def _answer(git: GitCommand, args: list[str]) -> str | None:
    process = git(args)
    answer = (process.stdout or "").strip()
    return answer if process.returncode == 0 and answer else None


def _parents(git: GitCommand, commit: str) -> Sequence[str] | None:
    listed = git(["rev-list", "--parents", "-n", "1", commit])
    return (listed.stdout or "").split()[1:] if listed.returncode == 0 else None


def _stored_record(git: GitCommand, branch: str) -> MergeRecord | None:
    head_ref, tip_ref = f"{RECORDED_HEAD_REF_PREFIX}{branch}", f"{MERGED_TIP_REF_PREFIX}{branch}"
    # why: for-each-ref opens no object, so the record is read even when the commits it names are unreadable
    listed = git(["for-each-ref", "--format=%(refname) %(objectname)", head_ref, tip_ref])
    if listed.returncode != 0:
        raise MergeGuardError(f"the merge record {head_ref} of branch '{branch}' cannot be read: {_git_text(listed)}")
    commits = dict(line.split(" ", 1) for line in (listed.stdout or "").splitlines() if " " in line)
    if head_ref not in commits:
        return None
    return MergeRecord(branch, commits[head_ref], commits.get(tip_ref, ""))


def _write_record(git: GitCommand, record: MergeRecord) -> None:
    # why: a record exists when its head ref exists, so the tip is written first and a half-written record is none
    for prefix, commit in ((MERGED_TIP_REF_PREFIX, record.merged_tip), (RECORDED_HEAD_REF_PREFIX, record.head)):
        written = git(["update-ref", f"{prefix}{record.branch}", commit])
        if written.returncode != 0:
            raise MergeGuardError(
                f"no merge was started on branch '{record.branch}': the merge record {prefix}{record.branch} "
                f"cannot be written: {_git_text(written)}"
            )


def _remove_record(git: GitCommand, record: MergeRecord) -> None:
    def attempt(_number: int) -> None:
        for prefix in (RECORDED_HEAD_REF_PREFIX, MERGED_TIP_REF_PREFIX):
            removed = git(["update-ref", "-d", f"{prefix}{record.branch}"])
            if removed.returncode != 0:
                logger.warning("the merge record %s%s was not removed: %s", prefix, record.branch, _git_text(removed))
                # why: a head ref without its tip ref would judge a right merge wrong, so both refs stay
                raise _RecordNotRemoved(_git_text(removed))

    BoundedRetry((_RecordNotRemoved,), lambda _error, _failed: None, wait_between_attempts).run(attempt)


def _without_record(git: GitCommand, record: MergeRecord, ending: MergeEnding) -> MergeEnding:
    try:
        _remove_record(git, record)
    except _RecordNotRemoved as last_attempt:
        # why: the next merge step would judge every later commit against this merge and take it off the branch
        if _stored_record(git, record.branch) is not None:
            raise MergeGuardError(
                f"{ending.message} The merge record {RECORDED_HEAD_REF_PREFIX}{record.branch} cannot be removed, "
                f"so no further step may build on branch '{record.branch}': {last_attempt}"
            ) from last_attempt
    return ending


def _readable_head(git: GitCommand, record: MergeRecord) -> str:
    head = _answer(git, _HEAD)
    if head is None:
        raise MergeGuardError(
            f"HEAD of branch '{record.branch}' cannot be read after the merge of {record.merged_tip}; the commit "
            f"recorded before the merge is {record.head}. The merge record {RECORDED_HEAD_REF_PREFIX}{record.branch} "
            "stays, and the host pushes nothing of the branch until it is put back."
        )
    return head


def recorded_merge(git: GitCommand, named_branch: str | None = None) -> MergeRecord | None:
    branch = named_branch or _answer(git, _CHECKED_OUT_BRANCH)
    return _stored_record(git, branch) if branch else None


def _settle(git: GitCommand, leftover: MergeRecord) -> None:
    ending = verify_merge_commit(git, leftover)
    if not ending.landed:
        logger.warning("the merge record left on branch '%s' was settled: %s", leftover.branch, ending.message)


def settle_leftover_merge(git: GitCommand) -> None:
    leftover = recorded_merge(git)
    if leftover is not None:
        _settle(git, leftover)


def record_merge(git: GitCommand, merged_tip: str) -> MergeRecord:
    branch = _answer(git, _CHECKED_OUT_BRANCH)
    if branch is None or _answer(git, _HEAD) is None:
        raise MergeGuardError(f"no merge of {merged_tip} was started: the checked-out branch or HEAD cannot be read")
    leftover = _stored_record(git, branch)
    if leftover is not None:
        _settle(git, leftover)
    # why: git merge refuses to start then, and the open merge of another commit would pass for the merge of this tip
    if _answer(git, _MERGE_HEAD) is not None:
        raise MergeGuardError(f"no merge of {merged_tip} was started: another merge is open on branch '{branch}'")
    head = _answer(git, _HEAD)
    tip = _answer(git, ["rev-parse", "--verify", f"{merged_tip}^{{commit}}"])
    if head is None or tip is None:
        raise MergeGuardError(
            f"no merge was started on branch '{branch}': HEAD or the tip to be merged ({merged_tip}) cannot be read"
        )
    record = MergeRecord(branch, head, tip)
    _write_record(git, record)
    return record


def resumed_merge(git: GitCommand) -> MergeRecord:
    branch, head, merge_head = (_answer(git, question) for question in (_CHECKED_OUT_BRANCH, _HEAD, _MERGE_HEAD))
    if branch is None or head is None or merge_head is None:
        raise MergeGuardError(
            "the merge in progress cannot be concluded: the checked-out branch, HEAD or MERGE_HEAD cannot be read"
        )
    stored = _stored_record(git, branch)
    if stored is not None and stored.head != head:
        _settle(git, stored)
        return resumed_merge(git)
    record = MergeRecord(branch, head, merge_head)
    if record != stored:
        _write_record(git, record)
    return record


def _file_states(git: GitCommand) -> set[str] | None:
    status = git(["status", "--porcelain", "--untracked-files=all"])
    return set((status.stdout or "").splitlines()) if status.returncode == 0 else None


def _left_behind(before: set[str] | None, after: set[str] | None) -> str | None:
    if before is None or after is None:
        return "The merge was not run again: git status cannot show whether it changed files."
    if before == after:
        return None
    changed = ", ".join(sorted({line[3:] for line in before ^ after}))
    return redact_agent_secrets(f"The merge was not run again: it stopped part-way and changed {changed}.")


def start_merge(git: GitCommand, record: MergeRecord, merge_args: Sequence[str]) -> MergeStart:
    def attempt(number: int) -> MergeStart:
        states_before = _file_states(git)
        merge = git(list(merge_args))
        start = MergeStart(merge.returncode, _git_text(merge), _answer(git, _MERGE_HEAD) is not None)
        if merge.returncode == 0:
            return start
        logger.warning("git merge into branch '%s' failed on attempt %d: %s", record.branch, number, start.git_text)
        if start.in_progress or _answer(git, _HEAD) != record.head:
            return start
        # why: files of a part-way merge block every further attempt, whose error would then hide the first one
        left_behind = _left_behind(states_before, _file_states(git))
        if left_behind is not None:
            return replace(start, git_text=f"{start.git_text} {left_behind}")
        raise _MergeNeverBegan(start)

    retry = BoundedRetry((_MergeNeverBegan,), lambda _error, _failed: None, wait_between_attempts)
    try:
        return retry.run(attempt)
    except _MergeNeverBegan as last_attempt:
        return last_attempt.start


def _is_merge_of(git: GitCommand, commit: str, first_parent: str, second_parent: str) -> bool:
    return _parents(git, commit) == [first_parent, second_parent]


def merge_parents_error(git: GitCommand, first_parent: str, second_parent: str) -> str | None:
    head = _answer(git, _HEAD)
    parents = _parents(git, head) if head else None
    if parents == [first_parent, second_parent]:
        return None
    found = " and ".join(parents) if parents else "no readable parent"
    return (
        f"the merge commit {head or 'at an unreadable HEAD'} has {found} as parents; "
        f"expected {first_parent} and {second_parent}, in this order"
    )


def verify_merge_commit(git: GitCommand, record: MergeRecord) -> MergeEnding:
    head = _readable_head(git, record)
    if head == record.merged_tip or _is_merge_of(git, head, record.head, record.merged_tip):
        landed = f"Branch '{record.branch}' holds the merge of {record.merged_tip} at {head}."
        return _without_record(git, record, MergeEnding(True, False, landed))
    return end_failed_merge(git, record)


def end_failed_merge(git: GitCommand, record: MergeRecord) -> MergeEnding:
    abort = git(["merge", "--abort"])
    head = _readable_head(git, record)
    # why: the exit code of the abort is not trusted alone; after a failed abort MERGE_HEAD tells if a merge is open
    is_still_open = abort.returncode != 0 and _answer(git, _MERGE_HEAD) is not None
    if head != record.head or is_still_open:
        _put_back(git, record, head)
    message = f"The merge was ended and branch '{record.branch}' is unchanged at {head}."
    if head != record.head:
        message = (
            f"Branch '{record.branch}' was put back from {head} to {record.head}; "
            f"the stray commit is kept under {STRAY_COMMIT_REF_PREFIX}{head}."
        )
    return _without_record(git, record, MergeEnding(False, head == record.head, message))


def _is_back(git: GitCommand, record: MergeRecord) -> bool:
    return _answer(git, _HEAD) == record.head and _answer(git, _MERGE_HEAD) is None


def _put_back(git: GitCommand, record: MergeRecord, moved_head: str) -> None:
    def failed_step(number: int) -> str | None:
        # why: a reset of a branch that is already back would drop work that was staged before the merge
        if _is_back(git, record):
            return None
        # why: once the branch has moved nothing names the stray commit, so it gets its ref before the reset
        if moved_head != record.head:
            kept = git(["update-ref", f"{STRAY_COMMIT_REF_PREFIX}{moved_head}", moved_head])
            if kept.returncode != 0:
                return f"attempt {number}: the ref of the stray commit cannot be written: {_git_text(kept)}"
        reset = git(["reset", "--merge", record.head])
        if _is_back(git, record):
            return None
        return f"attempt {number}: git reset --merge did not put the branch back: {_git_text(reset)}"

    def attempt(number: int) -> None:
        failure = failed_step(number)
        if failure is not None:
            logger.warning("putting branch '%s' back to %s failed on %s", record.branch, record.head, failure)
            raise _PutBackFailed(failure)

    try:
        BoundedRetry((_PutBackFailed,), lambda _error, _failed: None, wait_between_attempts).run(attempt)
    except _PutBackFailed as last_attempt:
        raise MergeGuardError(
            f"branch '{record.branch}' could not be put back: it is on {_answer(git, _HEAD) or 'an unreadable HEAD'} "
            f"and the commit recorded before the merge is {record.head}. The merge record "
            f"{RECORDED_HEAD_REF_PREFIX}{record.branch} stays, and the host pushes nothing of the branch until the "
            f"next merge step on it or a person has put it back: {last_attempt}"
        ) from last_attempt


def push_refusal(repo_dir: str, branch: str, source: str, commit_follows: bool = False) -> str | None:
    git = functools.partial(run_git, cwd=repo_dir, check=False)
    # why: a directory that is no repository holds no record
    if not os.path.isdir(repo_dir) or git(["rev-parse", "--git-dir"]).returncode != 0:
        return None
    try:
        record = _stored_record(git, branch)
    except MergeGuardError as unreadable_record:
        return str(unreadable_record)
    if record is None:
        return None
    judged = _answer(git, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"]) or _answer(
        git, ["rev-parse", "--verify", "--quiet", "--end-of-options", source]
    )
    if judged in (record.head, record.merged_tip) or (
        judged is not None and _is_merge_of(git, judged, record.head, record.merged_tip)
    ):
        proven = MergeEnding(True, False, f"Branch '{branch}' is proven right at {judged}.")
        try:
            _without_record(git, record, proven)
        except MergeGuardError as kept_record:
            # why: the proven tip may be pushed, but the next merge step would take a commit built on it off the branch
            return str(kept_record) if commit_follows else None
        return None
    return (
        f"branch '{branch}' is on {judged or 'an unreadable commit'}, which its last merge does not prove right: the "
        f"commit recorded before the merge is {record.head} and the merged tip is {record.merged_tip}. The next "
        f"merge step on the branch or a person must put the branch back; the merge record is "
        f"{RECORDED_HEAD_REF_PREFIX}{branch}"
    )
