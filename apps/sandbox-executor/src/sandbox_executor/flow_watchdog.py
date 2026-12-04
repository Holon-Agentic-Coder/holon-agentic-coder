from __future__ import annotations

import contextlib
import fcntl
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
RESUME_CAP_FAILURE_CLASS = "driver_lost_resume_cap"
ALL_STAGES = frozenset(stage.value for stage in FlowStage if stage is not FlowStage.COMPLETED)
_LOCK_SUFFIX = ".lock"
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


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def common_git_dir(start: str) -> str | None:
    try:
        result = run_git(["rev-parse", "--git-common-dir"], cwd=start, check=False)
    except (OSError, TimeoutError):
        return None
    common = (result.stdout or "").strip()
    if result.returncode != 0 or not common:
        return None
    return os.path.realpath(os.path.join(start, common))


def current_common_git_dir() -> str | None:
    return common_git_dir(".")


def pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    # why: under --interval a resumed driver is our child, and its unreaped zombie still answers kill(pid, 0)
    with contextlib.suppress(ChildProcessError):
        reaped, _ = os.waitpid(pid, os.WNOHANG)
        if reaped == pid:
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
        log.write(f"{utc_stamp(utc_now())} flow-watchdog resume: {shlex.join(argv)}\n".encode())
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


@dataclass(frozen=True)
class WatchdogDeps:
    spawn: Callable[[list[str], str, str], int] = spawn_detached
    now: Callable[[], datetime] = utc_now
    lock_dir: Callable[[], str | None] = current_common_git_dir
    pid_alive: Callable[[int], bool] = pid_alive


def lock_paths(directory: str) -> list[str]:
    return sorted(glob.glob(os.path.join(glob.escape(directory), f"{RUN_LOCK_PREFIX}*{_LOCK_SUFFIX}")))


def slug_from_lock_path(path: str) -> str:
    return os.path.basename(path).removeprefix(RUN_LOCK_PREFIX).removesuffix(_LOCK_SUFFIX)


def _lock_is_free(descriptor: int) -> bool:
    # why: a shared non-blocking probe released at once never blocks or disturbs the resumed run's exclusive takeover
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    fcntl.flock(descriptor, fcntl.LOCK_UN)
    return True


def observe_lock(path: str) -> LockObservation:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        held_by_other = not _lock_is_free(descriptor)
        chunks = []
        while chunk := os.read(descriptor, 4096):
            chunks.append(chunk)
    finally:
        os.close(descriptor)
    return LockObservation(path, held_by_other, b"".join(chunks).decode("utf-8", errors="replace"))


def _classify_holder(observation: LockObservation, holder: RunLockHolder) -> FlowFinding:
    found = FlowFinding(holder.slug, FlowState.ORPHANED, observation.path, holder=holder, worktree=holder.worktree)
    if holder.host != socket.gethostname():
        return replace(found, state=FlowState.UNKNOWN, reason=f"remote host {holder.host}")
    if holder.is_dead_here():
        return found
    if observation.held_by_other:
        return replace(found, state=FlowState.LIVE)
    return replace(found, state=FlowState.UNKNOWN, reason="holder pid alive but lock free")


def classify_lock(observation: LockObservation) -> FlowFinding:
    slug = slug_from_lock_path(observation.path)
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


def apply_budget(
    finding: FlowFinding, record: ResumeRecord, max_resumes: int, is_alive: Callable[[int], bool]
) -> tuple[FlowFinding, ResumeRecord]:
    if record.completed_stages != finding.completed_stages:
        record = replace(record, attempts=0, completed_stages=finding.completed_stages)
    if record.last_pid is not None and is_alive(record.last_pid):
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
        "observed_at": utc_stamp(observed_at),
    }


def _resume(finding: FlowFinding, record: ResumeRecord, deps: WatchdogDeps) -> tuple[FlowFinding, ResumeRecord]:
    log_path = resume_log_path(finding)
    pid = deps.spawn(resume_command(finding), finding.worktree, log_path)
    resumed = ResumeRecord(record.attempts + 1, finding.completed_stages, pid, utc_stamp(deps.now()))
    return replace(finding, state=FlowState.RESUMED, log=log_path), resumed


def _observe_existing(paths: Iterable[str]) -> list[LockObservation]:
    observations = []
    for path in paths:
        # why: a takeover may remove a lock file between the directory listing and the probe
        with contextlib.suppress(FileNotFoundError):
            observations.append(observe_lock(path))
    return observations


def _reap_exited_resumes(state: dict[str, ResumeRecord], is_alive: Callable[[int], bool]) -> None:
    # why: an exited resume left unreaped still looks like a live lock holder to the classification
    for record in state.values():
        if record.last_pid is not None:
            is_alive(record.last_pid)


def _settle_orphan(
    finding: FlowFinding, record: ResumeRecord, deps: WatchdogDeps, budget: tuple[int, bool]
) -> tuple[FlowFinding, ResumeRecord]:
    max_resumes, dry_run = budget
    budgeted, record = apply_budget(finding, record, max_resumes, deps.pid_alive)
    if budgeted.state is FlowState.ORPHANED and not dry_run:
        return _resume(budgeted, record, deps)
    return budgeted, record


def scan_once(directory: str, deps: WatchdogDeps, max_resumes: int, dry_run: bool) -> ScanResult:
    state = load_state(directory)
    _reap_exited_resumes(state, deps.pid_alive)
    updated = dict(state)
    findings: list[FlowFinding] = []
    diagnostics: list[dict[str, Any]] = []
    for observation in _observe_existing(lock_paths(directory)):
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
    parts = [utc_stamp(now), "flow-watchdog", finding.state.value, f"slug={shlex.quote(finding.slug)}"]
    parts.extend(f"{key}={shlex.quote(value)}" for key, value in details if value)
    return " ".join(parts)
