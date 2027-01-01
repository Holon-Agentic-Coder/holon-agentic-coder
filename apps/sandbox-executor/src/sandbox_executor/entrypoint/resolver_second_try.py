from __future__ import annotations

import contextlib
import dataclasses
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_executor import turn_process_table
from sandbox_executor.budgets import _ACTIVE_STAGE_TIMER, StageTimer, active_stage_timer, load_budgets
from sandbox_executor.entrypoint.resolver_turn_failure import TurnCutCause, record_cut_try
from sandbox_executor.entrypoint.review_loop_resolver import _ResolverTurnAttempt, active_turn_hooks
from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import select_ledger_commit_paths
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.turns import descendant_commands

_PARTIAL_DIR_NAME = "holon-resolver-partial"
_RETRYABLE_KINDS = frozenset({"stall", "turn", "signal", "memory"})
_DIFF_FLAGS = (
    "diff",
    "--cached",
    "--binary",
    "--no-renames",
    "--no-ext-diff",
    "--no-color",
    "--src-prefix=a/",
    "--dst-prefix=b/",
)
_clock = time.monotonic
_sleep = time.sleep

TurnRunner = Callable[[str], tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]]


class _PartialCopyError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class _SavedWork:
    files: tuple[str, ...]
    patch_path: str | None
    patch_bytes: bytes | None
    committed_sha: str | None


@dataclasses.dataclass
class TurnProcessTracker:
    root_pid: int | None = None
    root_pgid: int | None = None
    seen_pids: set[int] = dataclasses.field(default_factory=set)
    seen_pgids: set[int] = dataclasses.field(default_factory=set)

    def popen_factory(self, *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = subprocess.Popen(*args, **kwargs)
        self.root_pid = proc.pid
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid
        self.root_pgid = pgid
        self.seen_pids.add(proc.pid)
        self.seen_pgids.add(pgid)
        return proc

    def child_lister(self, root_pid: int) -> dict[int, str] | None:
        table = turn_process_table.process_table()
        if table is not None:
            for pid in turn_process_table._descendant_members(table, root_pid):
                self.seen_pids.add(pid)
                if pid in table:
                    self.seen_pgids.add(table[pid][1])
        return descendant_commands(root_pid, table_source=lambda: table)

    def snapshot_remaining(self) -> tuple[set[int], set[int]]:
        pids, pgids = set(self.seen_pids), set(self.seen_pgids)
        table = turn_process_table.process_table()
        if table is None:
            return pids, pgids
        roots = set(pids) | ({self.root_pid} if self.root_pid is not None else set())
        roots |= {pid for pid, (_ppid, pgid, _cpu, _reaped) in table.items() if pgid in pgids}
        for root in list(roots):
            for member in turn_process_table._descendant_members(table, root):
                pids.add(member)
                if member in table:
                    pgids.add(table[member][1])
        return pids, pgids


def _is_live_pid(pid: int) -> bool:
    with contextlib.suppress(ChildProcessError, OSError):
        os.waitpid(pid, os.WNOHANG)
    with contextlib.suppress(OSError):
        stat = Path("/proc", str(pid), "stat").read_text(encoding="utf-8", errors="replace")
        if stat[stat.rfind(")") + 2 :].startswith("Z"):
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _live_targets(pgids: set[int], pids: set[int], protected_pids: set[int]) -> set[int]:
    live = {pid for pid in pids if _is_live_pid(pid)}
    table = turn_process_table.process_table() or {} if pgids else {}
    return live | {
        pid
        for pid, (_ppid, pgid, _cpu, _reaped) in table.items()
        if pgid in pgids and pid > 1 and pid not in protected_pids and _is_live_pid(pid)
    }


def _send_and_wait(
    pgids: set[int], pids: set[int], protected_pids: set[int], sig: signal.Signals, timing: tuple[float, float]
) -> bool:
    for pgid in pgids:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, sig)
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, sig)
    deadline = _clock() + timing[0]
    while _live_targets(pgids, pids, protected_pids):
        if _clock() >= deadline:
            return False
        _sleep(timing[1])
    return True


def terminate_turn_processes(
    tracker: TurnProcessTracker, *, grace_seconds: float = 0.5, poll_interval: float = 0.05
) -> None:
    own_pid, parent_pid, own_pgid = os.getpid(), os.getppid(), os.getpgid(0)
    try:
        parent_pgid: int | None = os.getpgid(parent_pid)
    except OSError:
        parent_pgid = None
    protected_pids = {own_pid, parent_pid}
    protected_pgids = {pg for pg in (own_pgid, parent_pgid) if pg is not None}
    raw_pids, raw_pgids = tracker.snapshot_remaining()
    target_pgids = {pg for pg in raw_pgids if pg > 1 and pg not in protected_pgids}
    target_pids = {pid for pid in raw_pids if pid > 1 and pid not in protected_pids}
    if not target_pgids and not target_pids:
        return
    timing = (grace_seconds, poll_interval)
    if not _send_and_wait(target_pgids, target_pids, protected_pids, signal.SIGTERM, timing):
        _send_and_wait(target_pgids, target_pids, protected_pids, signal.SIGKILL, timing)


def _git_out(args: list[str], repo_dir: str, env: dict[str, str] | None = None) -> str:
    res = run_git(args, cwd=repo_dir, check=False, env=env)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip().splitlines()
        raise _PartialCopyError(f"git {args[0]} failed: {detail[-1] if detail else f'exit {res.returncode}'}")
    return res.stdout or ""


def _uncommitted_paths(repo_dir: str) -> list[str]:
    status = _git_out(["status", "--porcelain", "-z", "--untracked-files=all", "--no-renames"], repo_dir)
    paths = [rec[3:] for rec in status.split("\0") if len(rec) >= 4]
    ledger_paths = select_ledger_commit_paths(paths)
    return [p for p in paths if p not in ledger_paths and p != ".holon" and not p.startswith(".holon/")]


def _committed_work(repo_dir: str, base_head: str) -> tuple[str | None, list[str]]:
    if not base_head:
        return None, []
    count_raw = _git_out(["rev-list", "--count", f"{base_head}..HEAD"], repo_dir).strip()
    if not count_raw.isdigit() or int(count_raw) <= 0:
        return None, []
    head_sha = _git_out(["rev-parse", "HEAD"], repo_dir).strip()
    diff_out = _git_out(["diff", "--name-only", f"{base_head}..HEAD"], repo_dir)
    return head_sha, [line.strip() for line in diff_out.splitlines() if line.strip()]


def _write_patch_copy(repo_dir: str, iteration: int, paths: list[str]) -> tuple[str, bytes]:
    git_dir = _git_out(["rev-parse", "--absolute-git-dir"], repo_dir).strip()
    if not git_dir:
        raise _PartialCopyError("git rev-parse --absolute-git-dir printed nothing")
    partial_dir = os.path.join(git_dir, _PARTIAL_DIR_NAME)
    os.makedirs(partial_dir, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    patch_path = os.path.join(partial_dir, f"iter-{iteration}-try1-{stamp}.patch")
    scratch_index = f"{patch_path}.index"
    # why: a scratch index builds the patch without altering staged files in the real git index
    env = {**os.environ, "GIT_INDEX_FILE": scratch_index}
    try:
        _git_out(["read-tree", "HEAD"], repo_dir, env)
        _git_out(["update-index", "--add", "--remove", "--", *paths], repo_dir, env)
        _git_out([*_DIFF_FLAGS, f"--output={patch_path}", "HEAD"], repo_dir, env)
        if not os.path.getsize(patch_path):
            raise _PartialCopyError("uncommitted paths hold no change against HEAD")
        _git_out(["apply", "--check", "--reverse", patch_path], repo_dir)
        saved_bytes = Path(patch_path).read_bytes()
        os.chmod(patch_path, 0o444)
        return patch_path, saved_bytes
    except (_PartialCopyError, OSError, UnicodeError):
        with contextlib.suppress(OSError):
            os.remove(patch_path)
        raise
    finally:
        with contextlib.suppress(OSError):
            os.remove(scratch_index)


def _ensure_patch_intact(patch_path: str | None, saved_bytes: bytes | None) -> None:
    if patch_path is None or saved_bytes is None:
        return
    with contextlib.suppress(OSError):
        if Path(patch_path).read_bytes() == saved_bytes:
            return
    parent = os.path.dirname(patch_path)
    os.makedirs(parent, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(patch_path, 0o644)
    fd, tmp_path = tempfile.mkstemp(prefix=".patch-restore-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(saved_bytes)
        os.replace(tmp_path, patch_path)
        os.chmod(patch_path, 0o444)
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)


def _collect_saved_work(repo_dir: str, iteration: int, base_head: str) -> _SavedWork | None:
    uncommitted = _uncommitted_paths(repo_dir)
    committed_sha, committed_files = _committed_work(repo_dir, base_head)
    if not uncommitted and not committed_sha:
        return None
    patch_path, patch_bytes = _write_patch_copy(repo_dir, iteration, uncommitted) if uncommitted else (None, None)
    return _SavedWork(tuple(dict.fromkeys([*committed_files, *uncommitted])), patch_path, patch_bytes, committed_sha)


def _build_second_try_prompt(original_prompt: str, cause: TurnCutCause, saved: _SavedWork) -> str:
    file_lines = "\n".join(f"- `{path}`" for path in saved.files)
    lines = [
        original_prompt,
        "",
        "## Previous try was cut off (second try)",
        f"The first try ended after {cause.elapsed_seconds:.0f}s: {redact_agent_secrets(cause.summary)}.",
        "Its edits are still in the working tree and have not been tested.",
        "Files changed by the first try:",
        file_lines,
    ]
    if saved.patch_path:
        lines.append(f"Saved copy of the first try's uncommitted edits: `{saved.patch_path}`")
    if saved.committed_sha:
        lines.append(f"Commit from the first try still on the branch: `{saved.committed_sha}`")
    if cause.oom_killed:
        lines.append("The first try hit the container memory limit. Do not run many commands in parallel.")
    lines.append(
        "Continue from these edits, complete the fix for every finding above, "
        "and write the complete JSON list of dispositions to the dispositions file."
    )
    return "\n".join(lines)


@dataclasses.dataclass
class ResolverSecondTry:
    repo_dir: str
    iteration: int
    pre_resolver_head: str
    take_turn: TurnRunner
    used: bool = False
    cut_tries: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    timer: StageTimer = dataclasses.field(
        default_factory=lambda: StageTimer("review", load_budgets(os.environ).stage_seconds("review_iteration"), _clock)
    )

    def _invoke_tracked(
        self, prompt: str
    ) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]], TurnProcessTracker]:
        tracker = TurnProcessTracker()
        active = _ACTIVE_STAGE_TIMER.get()
        timer_ctx = contextlib.nullcontext() if active is not None else active_stage_timer(self.timer)
        hooks = {"popen_factory": tracker.popen_factory, "child_lister": tracker.child_lister}
        with timer_ctx, active_turn_hooks(hooks):
            attempt, park, step_downs = self.take_turn(prompt)
        return attempt, park, step_downs, tracker

    def _is_eligible(self, attempt: _ResolverTurnAttempt, park: dict[str, Any] | None) -> bool:
        return (
            not self.used
            and attempt.error is not None
            and attempt.quota_stop is None
            and park is None
            and not attempt.head_refused
            and attempt.cause is not None
            and attempt.cause.kind in _RETRYABLE_KINDS
            and self.timer.has_time_left()
        )

    def _record_and_return(
        self, attempt: _ResolverTurnAttempt, park: dict[str, Any] | None, step_downs: list[dict[str, Any]]
    ) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
        if attempt.cause is not None and attempt.cause.kind in _RETRYABLE_KINDS:
            record_cut_try(self.cut_tries, len(self.cut_tries) + 1, attempt.cause)
        return attempt, park, step_downs

    def run_turn(self, prompt: str) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
        attempt, park, step_downs, tracker = self._invoke_tracked(prompt)
        if not self._is_eligible(attempt, park):
            return self._record_and_return(attempt, park, step_downs)
        assert attempt.cause is not None
        cause = attempt.cause
        terminate_turn_processes(tracker)
        try:
            saved = _collect_saved_work(self.repo_dir, self.iteration, self.pre_resolver_head)
        except (_PartialCopyError, OSError, UnicodeError) as exc:
            print(f"Resolver second try skipped: could not save edit copy ({exc})", file=sys.stderr)
            return self._record_and_return(attempt, park, step_downs)
        if saved is None:
            return self._record_and_return(attempt, park, step_downs)
        record_cut_try(self.cut_tries, len(self.cut_tries) + 1, cause, patch_path=saved.patch_path)
        self.used = True
        try:
            second, second_park, second_downs, second_tracker = self._invoke_tracked(
                _build_second_try_prompt(prompt, cause, saved)
            )
            if second.cause is not None and second.cause.kind in _RETRYABLE_KINDS:
                terminate_turn_processes(second_tracker)
        finally:
            _ensure_patch_intact(saved.patch_path, saved.patch_bytes)
        all_downs = [*step_downs, *second_downs]
        if second.error is None:
            return second, second_park, all_downs
        if second.cause is not None and second.cause.kind in _RETRYABLE_KINDS:
            record_cut_try(self.cut_tries, len(self.cut_tries) + 1, second.cause, patch_path=saved.patch_path)
        copy_ref = f"saved copy: {saved.patch_path}" if saved.patch_path else f"saved commit: {saved.committed_sha}"
        merged = dataclasses.replace(
            second,
            error=f"{attempt.error}; second try failed: {second.error}; {copy_ref}",
            output_tail=second.output_tail or attempt.output_tail,
        )
        return merged, second_park, all_downs
