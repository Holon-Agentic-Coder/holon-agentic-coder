from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import signal
import subprocess
import threading
from collections.abc import Callable, Mapping
from typing import Any

from sandbox_executor.git import run_git

logger = logging.getLogger(__name__)

SUITE_RECORD_FILE = "holon-background-suite.json"
CHECKOUT_DIR_PREFIX = "holon-background-tests-"
CHECKOUT_NAME = "checkout"
_PROC_ROOT = "/proc"
_PROC_START_TIME_FIELD = 19
_CLOSED_REASON = "the background test measurement was closed before the suite started"

Session = Callable[..., "subprocess.CompletedProcess[str]"]
StartTimeReader = Callable[[int], str | None]
GroupKiller = Callable[[int, int], None]


def _proc_start_time(pid: int) -> str | None:
    try:
        with open(os.path.join(_PROC_ROOT, str(pid), "stat"), encoding="utf-8") as stat:
            fields = stat.read().rsplit(")", 1)[1].split()
        return fields[_PROC_START_TIME_FIELD]
    except (OSError, IndexError):
        return None


def _ps_start_time(pid: int) -> str | None:
    try:
        listed = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return (listed.stdout.strip() or None) if listed.returncode == 0 else None


def process_start_time(pid: int) -> str | None:
    # why: Linux exposes the start time in /proc; macOS has no /proc, so ps reports it there.
    return _proc_start_time(pid) if os.path.isdir(_PROC_ROOT) else _ps_start_time(pid)


def suite_record_path(repo_dir: str) -> str:
    # why: the per-worktree git dir keeps one record per flow worktree, so a flow never stops another flow's suite.
    git_dir = run_git(["rev-parse", "--absolute-git-dir"], cwd=repo_dir, check=False)
    return os.path.join(git_dir.stdout.strip(), SUITE_RECORD_FILE) if git_dir.returncode == 0 else ""


def _read_record(record_path: str) -> dict[str, Any] | None:
    try:
        with open(record_path, encoding="utf-8") as record_file:
            record = json.load(record_file)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _recorded_pid(record: Mapping[str, Any]) -> int | None:
    pid = record.get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None


def _remove_record(record_path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(record_path)


def _write_record(record_path: str, record: Mapping[str, Any]) -> bool:
    unfinished = f"{record_path}.unfinished"
    try:
        with open(unfinished, "w", encoding="utf-8") as record_file:
            json.dump(dict(record), record_file)
        # why: a reader never sees a half-written record, which would hide the checkout it names.
        os.replace(unfinished, record_path)
    except OSError as exc:
        logger.warning("Could not write the background suite record %s: %s", record_path, exc)
        _remove_record(unfinished)
        return False
    return True


def remove_checkout(repo_dir: str, checkout: str) -> None:
    if not checkout:
        return
    removed = run_git(["worktree", "remove", "--force", checkout], cwd=repo_dir, check=False)
    if removed.returncode != 0:
        logger.warning("Could not remove the background test checkout %s: %s", checkout, removed.stderr)
    temp_dir = os.path.dirname(checkout)
    if os.path.basename(checkout) == CHECKOUT_NAME and os.path.basename(temp_dir).startswith(CHECKOUT_DIR_PREFIX):
        shutil.rmtree(temp_dir, ignore_errors=True)
    if removed.returncode != 0:
        # why: a failed remove leaves a registration whose directory is now gone; prune drops only such entries.
        run_git(["worktree", "prune"], cwd=repo_dir, check=False)


def _stop_recorded_group(record: Mapping[str, Any], read_start_time: StartTimeReader, kill_group: GroupKiller) -> None:
    pid, recorded_start = _recorded_pid(record), record.get("process_start_time")
    live_start = read_start_time(pid) if pid is not None else None
    if pid is None or not recorded_start or live_start != recorded_start:
        logger.info("Leaving recorded background suite process %s alone: its start time does not match.", pid)
        return
    try:
        kill_group(pid, signal.SIGKILL)
    except OSError as exc:
        logger.warning("Could not stop the left-behind background suite group %s: %s", pid, exc)


def stop_left_behind(
    repo_dir: str, record_path: str, read_start_time: StartTimeReader, kill_group: GroupKiller
) -> bool:
    record = _read_record(record_path) if record_path else None
    if record is None:
        return False
    _stop_recorded_group(record, read_start_time, kill_group)
    checkout = record.get("checkout")
    remove_checkout(repo_dir, checkout if isinstance(checkout, str) else "")
    _remove_record(record_path)
    return True


class SuiteProcess:
    def __init__(self, session: Session, read_start_time: StartTimeReader, kill_group: GroupKiller) -> None:
        self._session = session
        self._read_start_time = read_start_time
        self._kill_group = kill_group
        self._lock = threading.Lock()
        self._process: Any = None
        self._closed = False
        self._record_path = ""
        self._record: dict[str, Any] = {}
        self.cancelled = threading.Event()

    def track(self, record_path: str, commit: str, checkout: str) -> bool:
        self._record = {"commit": commit, "checkout": checkout}
        if not record_path or not _write_record(record_path, self._record):
            return False
        self._record_path = record_path
        return True

    def untrack(self) -> None:
        with self._lock:
            record_path, self._record_path = self._record_path, ""
        if record_path:
            _remove_record(record_path)

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        with self._lock:
            if self._closed:
                raise OSError(_CLOSED_REASON)
        try:
            return self._session(argv, cwd, timeout, env, on_spawn=self._spawned)
        finally:
            # why: the process ended and its pid may be reused, so the record keeps only the checkout until the close.
            self._rewrite_record({})

    def _spawned(self, process: Any) -> None:
        with self._lock:
            self._process = process
            closed = self._closed
        self._rewrite_record({"pid": process.pid, "process_start_time": self._read_start_time(process.pid)})
        if closed:
            self._kill_group_of(process)

    def _rewrite_record(self, process_fields: Mapping[str, Any]) -> None:
        with self._lock:
            if self._record_path:
                _write_record(self._record_path, {**process_fields, **self._record})

    def ended(self) -> bool:
        with self._lock:
            process = self._process
        return process is not None and process.poll() is not None

    def kill(self) -> None:
        with self._lock:
            self._closed = True
            process = self._process
        self.cancelled.set()
        if process is not None:
            self._kill_group_of(process)

    def _kill_group_of(self, process: Any) -> None:
        if process.poll() is not None:
            return
        try:
            self._kill_group(process.pid, signal.SIGKILL)
        except OSError as exc:
            logger.warning("Could not kill the background test process group %s: %s", process.pid, exc)
