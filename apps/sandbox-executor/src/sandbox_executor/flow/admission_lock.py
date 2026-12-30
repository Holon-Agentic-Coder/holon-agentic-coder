from __future__ import annotations

import contextlib
import fcntl
import glob
import json
import os
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from sandbox_executor.flow.in_flight import GitRunner
from sandbox_executor.flow.run_lock import RUN_LOCK_PREFIX
from sandbox_executor.flow.run_lock_record import RunLockHolder
from sandbox_executor.git import run_git as _run_git
from sandbox_executor.github_rate_limit_scope import deferring_rate_limit_waits

# why: the common git dir is shared by every worktree and never holds a tracked path
ADMISSION_LOCK_NAME = "holon-admission.lock"
# why: the bound outlasts a burst of holders, each bounded by tens of gh calls, and a timeout is a retryable refusal
ADMISSION_LOCK_TIMEOUT_SECONDS = 1800.0
ADMISSION_LOCK_POLL_SECONDS = 0.1
_CONTENTION_KIND = "admission_lock_contention"
_PROGRESS_INTERVAL_SECONDS = 30.0
_HOLDER_SLUG = "admission"
_monotonic = time.monotonic
_sleep = time.sleep

Reporter = Callable[[str], None]


class AdmissionLockError(RuntimeError):
    def __init__(self, message: str, kind: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind


def admission_lock_path(repo_dir: str, run_git: GitRunner | None = None) -> str:
    result = (
        run_git(["rev-parse", "--git-common-dir"], repo_dir)
        if run_git is not None
        else _run_git(["rev-parse", "--git-common-dir"], cwd=repo_dir, check=False)
    )
    common_dir = (result.stdout or "").strip()
    if result.returncode != 0 or not common_dir:
        detail = (result.stderr or "").strip()[:300] or "no output"
        raise AdmissionLockError(f"'git rev-parse --git-common-dir' failed: {detail}")
    return os.path.join(os.path.abspath(os.path.join(repo_dir, common_dir)), ADMISSION_LOCK_NAME)


def _ignore_report(_line: str) -> None:
    return None


def _open_lock(path: str) -> int:
    try:
        return os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        raise AdmissionLockError(f"the admission lock {path} could not be opened: {exc}") from exc


def _try_flock(descriptor: int) -> bool:
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _describe_holder(holder: RunLockHolder | None) -> str:
    return holder.describe() if holder is not None else "an unrecorded holder"


def _record_holder(descriptor: int, path: str, worktree: str) -> None:
    record = json.dumps(asdict(RunLockHolder.current(_HOLDER_SLUG, worktree, "")), sort_keys=True).encode("utf-8")
    try:
        os.ftruncate(descriptor, 0)
        os.pwrite(descriptor, record, 0)
        os.fsync(descriptor)
    except OSError as exc:
        raise AdmissionLockError(f"the admission lock {path} could not record its holder: {exc}") from exc


def _clear_holder(descriptor: int) -> None:
    # why: the decision is already made; a stale record names a pid that the next waiter sees as dead or unlocked
    with contextlib.suppress(OSError):
        os.ftruncate(descriptor, 0)


def _same_file(descriptor: int, path: str) -> bool:
    try:
        on_disk, opened = os.stat(path), os.fstat(descriptor)
    except FileNotFoundError:
        return False
    return (on_disk.st_dev, on_disk.st_ino) == (opened.st_dev, opened.st_ino)


@contextmanager
def _takeover_guard(path: str) -> Generator[None]:
    guard = _open_lock(f"{path}.takeover")
    try:
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield
    finally:
        os.close(guard)


def _recover_dead_holder(descriptor: int, path: str, report: Reporter) -> bool:
    dead = RunLockHolder.from_text(_read_lock_text(descriptor))
    # why: the kernel keeps the flock while a forked child holds the inherited descriptor, so a dead pid alone does
    # why: not free the lock; a live, remote, unreadable or empty holder is never broken
    if dead is None or not dead.is_dead_here():
        return False
    # why: re-checking under the guard stops one waiter unlinking a file another has just locked
    with _takeover_guard(path):
        if not _same_file(descriptor, path):
            return True
        if _try_flock(descriptor):
            # why: the holder released meanwhile; the probe must not keep an unrecorded lock, so the caller retries
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            return True
        if RunLockHolder.from_text(_read_lock_text(descriptor)) != dead:
            return False
        try:
            os.unlink(path)
        except OSError:
            return False
    report(f"Stage 3 admission: recovered the admission lock from dead holder {dead.describe()}.")
    return True


@dataclass
class _LockWait:
    path: str
    worktree: str
    timeout_seconds: float
    poll_seconds: float
    report: Reporter
    descriptor: int = -1
    started: float = 0.0
    next_check: float = 0.0

    def acquire(self) -> int:
        self.descriptor = _open_lock(self.path)
        self.started = self.next_check = _monotonic()
        try:
            # why: the kernel drops a dead holder's flock, so a crashed flow never wedges admission (one host only)
            while not self._locked():
                self._wait_once()
        except BaseException:
            self._close()
            raise
        return self.descriptor

    def _locked(self) -> bool:
        if not _try_flock(self.descriptor):
            return False
        # why: a recovering waiter replaces the file under the guard, so the holder is recorded under it too
        with _takeover_guard(self.path):
            if _same_file(self.descriptor, self.path):
                _record_holder(self.descriptor, self.path, self.worktree)
                return True
        # why: a recovering waiter may have replaced the file this descriptor locked
        fcntl.flock(self.descriptor, fcntl.LOCK_UN)
        self._reopen()
        return False

    def _wait_once(self) -> None:
        now = _monotonic()
        if not _same_file(self.descriptor, self.path):
            self._reopen()
            return
        if now - self.started >= self.timeout_seconds:
            raise self._contention()
        if now >= self.next_check:
            self.next_check = now + _PROGRESS_INTERVAL_SECONDS
            if _recover_dead_holder(self.descriptor, self.path, self.report):
                self._reopen()
                return
            self._report_progress(now - self.started)
        _sleep(self.poll_seconds)

    def _reopen(self) -> None:
        self._close()
        self.descriptor = _open_lock(self.path)

    def _close(self) -> None:
        if self.descriptor >= 0:
            os.close(self.descriptor)
            self.descriptor = -1

    def _report_progress(self, elapsed: float) -> None:
        holder = _describe_holder(RunLockHolder.from_text(_read_lock_text(self.descriptor)))
        self.report(
            f"Stage 3 admission: waiting for the admission lock held by {holder}; "
            f"{elapsed:.0f} s of {self.timeout_seconds:g} s."
        )

    def _contention(self) -> AdmissionLockError:
        holder = _describe_holder(RunLockHolder.from_text(_read_lock_text(self.descriptor)))
        return AdmissionLockError(
            f"another flow held the admission lock {self.path} for more than {self.timeout_seconds:g} s "
            f"(holder: {holder})",
            kind=_CONTENTION_KIND,
        )


@contextmanager
def admission_lock(
    repo_dir: str,
    run_git: GitRunner | None = None,
    timeout_seconds: float = ADMISSION_LOCK_TIMEOUT_SECONDS,
    poll_seconds: float = ADMISSION_LOCK_POLL_SECONDS,
    report: Reporter | None = None,
) -> Generator[str]:
    path = admission_lock_path(repo_dir, run_git)
    descriptor = _LockWait(path, repo_dir, timeout_seconds, poll_seconds, report or _ignore_report).acquire()
    try:
        try:
            # why: a holder that slept for a GitHub rate limit would stop every admission of the workspace
            with deferring_rate_limit_waits():
                yield path
        finally:
            _clear_holder(descriptor)
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _read_lock_text(descriptor: int) -> str:
    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    while chunk := os.read(descriptor, 4096):
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _live_holder_worktree(path: str) -> str | None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        try:
            # why: a non-blocking shared flock probes an exclusive runner lock without mutating or creating files
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = RunLockHolder.from_text(_read_lock_text(descriptor))
            # why: a forked child can inherit a dead runner's flock fd, so dead local pids count as parked
            if holder is None or holder.is_dead_here():
                return None
            return os.path.realpath(holder.worktree)
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return None
    finally:
        os.close(descriptor)


def _live_runner_worktrees(repo_dir: str, run_git: GitRunner | None = None) -> frozenset[str]:
    common_dir = os.path.dirname(admission_lock_path(repo_dir, run_git))
    pattern = os.path.join(glob.escape(common_dir), f"{RUN_LOCK_PREFIX}*.lock")
    return frozenset(worktree for path in glob.glob(pattern) if (worktree := _live_holder_worktree(path)) is not None)
