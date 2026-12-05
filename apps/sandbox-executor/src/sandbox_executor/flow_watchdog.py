from __future__ import annotations

import contextlib
import fcntl
import functools
import glob
import json
import os
import shlex
import socket
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.context import FlowStage
from sandbox_executor.flow.run_lock import RUN_LOCK_PREFIX
from sandbox_executor.flow.run_lock_record import RunLockHolder
from sandbox_executor.git import run_git

WATCHDOG_STATE_NAME = "holon-flow-watchdog.json"
DEFAULT_MAX_RESUMES = 3
# why: a running resume holds the run lock, so its pid only explains an orphaned slug while it is still starting up
RESUME_GRACE_SECONDS = 600
RESUME_CAP_FAILURE_CLASS = "driver_lost_resume_cap"
ALL_STAGES = frozenset(stage.value for stage in FlowStage if stage is not FlowStage.COMPLETED)
_LOCK_SUFFIX = ".lock"
UTC_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_FLOW_CLI = ("-m", "sandbox_executor.cli", "flow")


class FlowState(StrEnum):
    LIVE = "live"
    FINISHED = "finished"
    COMPLETED = "completed"
    ORPHANED = "orphaned"
    RESUMED = "resumed"
    RESUMING = "resuming"
    CAPPED = "capped"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class LockObservation:
    path: str
    held_by_other: bool
    text: str


@dataclass(frozen=True)
class FlowFinding:
    slug: str
    state: FlowState
    lock_path: str
    reason: str = ""
    holder: RunLockHolder | None = None
    worktree: str = ""
    checkpoint: str = ""
    completed_stages: tuple[str, ...] = ()
    log: str = ""


@dataclass(frozen=True)
class ResumeRecord:
    attempts: int = 0
    completed_stages: tuple[str, ...] = ()
    last_pid: int | None = None
    last_resumed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempts": self.attempts,
            "completed_stages": list(self.completed_stages),
            "last_pid": self.last_pid,
            "last_resumed_at": self.last_resumed_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ResumeRecord:
        try:
            last_pid = data.get("last_pid")
            return cls(
                attempts=int(data.get("attempts", 0)),
                completed_stages=tuple(str(stage) for stage in data.get("completed_stages", [])),
                last_pid=None if last_pid is None else int(last_pid),
                last_resumed_at=str(data.get("last_resumed_at", "")),
            )
        except (AttributeError, TypeError, ValueError):
            return cls()


@dataclass(frozen=True)
class ScanResult:
    findings: tuple[FlowFinding, ...]
    diagnostics: tuple[dict[str, Any], ...]


def common_git_dir(start: str) -> str | None:
    try:
        result = run_git(["rev-parse", "--git-common-dir"], cwd=start, check=False)
    except (OSError, TimeoutError):
        return None
    common = (result.stdout or "").strip()
    if result.returncode != 0 or not common:
        return None
    return os.path.realpath(os.path.join(start, common))


def pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def spawn_detached(argv: list[str], cwd: str, log_path: str) -> int:
    with open(log_path, "ab", buffering=0) as log:
        log.write(f"{datetime.now(UTC).strftime(UTC_STAMP_FORMAT)} flow-watchdog resume: {shlex.join(argv)}\n".encode())
        # why: a new session keeps the resumed driver alive when the watchdog's terminal or scheduler job ends
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return process.pid


_UTC_CLOCK = functools.partial(datetime.now, UTC)
_CURRENT_COMMON_GIT_DIR = functools.partial(common_git_dir, ".")


@dataclass(frozen=True)
class WatchdogDeps:
    spawn: Callable[[list[str], str, str], int] = spawn_detached
    now: Callable[[], datetime] = _UTC_CLOCK
    lock_dir: Callable[[], str | None] = _CURRENT_COMMON_GIT_DIR
    pid_alive: Callable[[int], bool] = pid_alive


def _read_text(descriptor: int) -> str:
    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks = []
    while chunk := os.read(descriptor, 4096):
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def observe_lock(path: str) -> LockObservation:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        text = _read_text(descriptor)
        holder = RunLockHolder.from_text(text)
        # why: only a local holder whose pid answers needs the flock to tell live from orphaned, and every probe can
        # why: briefly fail a concurrent run's non-blocking exclusive acquisition, so nothing else is probed
        if holder is None or holder.host != socket.gethostname() or holder.is_dead_here():
            return LockObservation(path, False, text)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return LockObservation(path, True, text)
        try:
            # why: no run can rewrite the record while the shared lock is held, so this read matches the free lock
            return LockObservation(path, False, _read_text(descriptor))
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _classify_holder(observation: LockObservation, holder: RunLockHolder) -> FlowFinding:
    found = FlowFinding(holder.slug, FlowState.ORPHANED, observation.path, holder=holder, worktree=holder.worktree)
    if holder.host != socket.gethostname():
        return replace(found, state=FlowState.UNKNOWN, reason=f"remote host {holder.host}")
    # why: a clean release empties the file, so a record under a free lock is orphaned even if its pid was reused
    if observation.held_by_other and not holder.is_dead_here():
        return replace(found, state=FlowState.LIVE)
    return found


def classify_lock(observation: LockObservation) -> FlowFinding:
    slug = os.path.basename(observation.path).removeprefix(RUN_LOCK_PREFIX).removesuffix(_LOCK_SUFFIX)
    if not observation.text.strip():
        return FlowFinding(slug, FlowState.FINISHED, observation.path)
    holder = RunLockHolder.from_text(observation.text)
    if holder is None:
        return FlowFinding(slug, FlowState.UNKNOWN, observation.path, reason="unparsable record")
    return _classify_holder(observation, holder)


def attach_checkpoint(finding: FlowFinding) -> FlowFinding:
    if finding.state is not FlowState.ORPHANED or finding.holder is None:
        return finding
    path = get_default_checkpoint_path(finding.holder.worktree, finding.holder.slug)
    if not os.path.isfile(path):
        return replace(finding, state=FlowState.UNKNOWN, reason="no checkpoint")
    located = replace(finding, checkpoint=path)
    try:
        checkpoint = load_checkpoint(path)
    except (OSError, ValueError, KeyError, TypeError):
        return replace(located, state=FlowState.UNKNOWN, reason="unreadable checkpoint")
    completed = tuple(str(stage) for stage in checkpoint.completed_stages)
    located = replace(located, completed_stages=completed)
    if checkpoint.current_stage == FlowStage.COMPLETED or set(completed) >= ALL_STAGES:
        return replace(located, state=FlowState.COMPLETED)
    return located


def load_state(directory: str) -> dict[str, ResumeRecord]:
    try:
        with open(os.path.join(directory, WATCHDOG_STATE_NAME), encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(slug): ResumeRecord.from_dict(entry) for slug, entry in raw.items()}


def save_state(directory: str, state: dict[str, ResumeRecord]) -> None:
    path = os.path.join(directory, WATCHDOG_STATE_NAME)
    staged = f"{path}.tmp"
    with open(staged, "w", encoding="utf-8") as handle:
        json.dump({slug: record.to_dict() for slug, record in state.items()}, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(staged, path)


def _resume_starting(record: ResumeRecord, deps: WatchdogDeps) -> bool:
    try:
        resumed_at = datetime.strptime(record.last_resumed_at, UTC_STAMP_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return False
    age = (deps.now() - resumed_at).total_seconds()
    return record.last_pid is not None and 0 <= age < RESUME_GRACE_SECONDS and deps.pid_alive(record.last_pid)


def apply_budget(
    finding: FlowFinding, record: ResumeRecord, max_resumes: int, deps: WatchdogDeps
) -> tuple[FlowFinding, ResumeRecord]:
    if record.completed_stages != finding.completed_stages:
        record = replace(record, attempts=0, completed_stages=finding.completed_stages)
    if _resume_starting(record, deps):
        return replace(finding, state=FlowState.RESUMING, reason=f"resume pid {record.last_pid} still running"), record
    if record.attempts >= max_resumes:
        return replace(finding, state=FlowState.CAPPED, reason=f"{record.attempts} resumes without progress"), record
    return finding, record


def resume_command(finding: FlowFinding) -> list[str]:
    checkpoint, worktree = os.path.abspath(finding.checkpoint), os.path.abspath(finding.worktree)
    return [sys.executable, *_FLOW_CLI, "--checkpoint", checkpoint, "--target-worktree", worktree]


def resume_log_path(finding: FlowFinding) -> str:
    checkpoint_key = os.path.basename(finding.checkpoint).removeprefix("checkpoint-").removesuffix(".json")
    return os.path.join(os.path.dirname(finding.checkpoint), f"flow-watchdog-{checkpoint_key}.log")


def resume_cap_diagnostic(finding: FlowFinding, record: ResumeRecord, observed_at: datetime) -> dict[str, Any]:
    return {
        "failure_class": RESUME_CAP_FAILURE_CLASS,
        "slug": finding.slug,
        "checkpoint": finding.checkpoint,
        "completed_stages": list(finding.completed_stages),
        "attempts": record.attempts,
        "resume_command": shlex.join(resume_command(finding)),
        "observed_at": observed_at.astimezone(UTC).strftime(UTC_STAMP_FORMAT),
    }


def _resume(finding: FlowFinding, record: ResumeRecord, deps: WatchdogDeps) -> tuple[FlowFinding, ResumeRecord]:
    log_path = resume_log_path(finding)
    pid = deps.spawn(resume_command(finding), finding.worktree, log_path)
    resumed_at = deps.now().astimezone(UTC).strftime(UTC_STAMP_FORMAT)
    resumed = ResumeRecord(record.attempts + 1, finding.completed_stages, pid, resumed_at)
    return replace(finding, state=FlowState.RESUMED, log=log_path), resumed


def _observe_existing(paths: Iterable[str]) -> list[LockObservation]:
    observations = []
    for path in paths:
        # why: a takeover may remove a lock file between the directory listing and the probe
        with contextlib.suppress(FileNotFoundError):
            observations.append(observe_lock(path))
    return observations


def _reap_exited_resumes(state: dict[str, ResumeRecord]) -> None:
    # why: under --interval a resumed driver is our child, and its unreaped zombie still answers kill(pid, 0)
    for record in state.values():
        if record.last_pid is not None and record.last_pid > 1:
            with contextlib.suppress(ChildProcessError):
                os.waitpid(record.last_pid, os.WNOHANG)


def _settle_orphan(
    finding: FlowFinding, record: ResumeRecord, deps: WatchdogDeps, budget: tuple[int, bool]
) -> tuple[FlowFinding, ResumeRecord]:
    max_resumes, dry_run = budget
    budgeted, record = apply_budget(finding, record, max_resumes, deps)
    if budgeted.state is FlowState.ORPHANED and not dry_run:
        return _resume(budgeted, record, deps)
    return budgeted, record


def scan_once(directory: str, deps: WatchdogDeps, max_resumes: int, dry_run: bool) -> ScanResult:
    state = load_state(directory)
    _reap_exited_resumes(state)
    updated = dict(state)
    findings: list[FlowFinding] = []
    diagnostics: list[dict[str, Any]] = []
    lock_paths = glob.glob(os.path.join(glob.escape(directory), f"{RUN_LOCK_PREFIX}*{_LOCK_SUFFIX}"))
    for observation in _observe_existing(sorted(lock_paths)):
        finding = attach_checkpoint(classify_lock(observation))
        if finding.state in (FlowState.FINISHED, FlowState.COMPLETED):
            updated.pop(finding.slug, None)
        if finding.state is FlowState.ORPHANED:
            record = state.get(finding.slug, ResumeRecord())
            finding, updated[finding.slug] = _settle_orphan(finding, record, deps, (max_resumes, dry_run))
        if finding.state is FlowState.CAPPED:
            diagnostics.append(resume_cap_diagnostic(finding, updated[finding.slug], deps.now()))
        findings.append(finding)
    if not dry_run and updated != state:
        save_state(directory, updated)
    return ScanResult(tuple(findings), tuple(diagnostics))


def format_finding_line(finding: FlowFinding, now: datetime) -> str:
    details = (("checkpoint", finding.checkpoint), ("log", finding.log), ("reason", finding.reason))
    stamp = now.astimezone(UTC).strftime(UTC_STAMP_FORMAT)
    parts = [stamp, "flow-watchdog", finding.state.value, f"slug={shlex.quote(finding.slug)}"]
    parts.extend(f"{key}={shlex.quote(value)}" for key, value in details if value)
    return " ".join(parts)
