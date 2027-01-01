from __future__ import annotations

import contextlib
import contextvars
import os
import signal
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import select_ledger_commit_paths
from sandbox_executor.turns import descendant_commands

_PARTIAL_DIR_NAME = "holon-resolver-partial"
_clock = time.monotonic

_ACTIVE_PROCESS_TRACKER: contextvars.ContextVar[TurnProcessTracker | None] = contextvars.ContextVar(
    "holon_resolver_process_tracker", default=None
)


class PartialCopyError(Exception):
    pass


def _pid_is_alive(pid: int) -> bool:
    with contextlib.suppress(ChildProcessError, OSError):
        os.waitpid(pid, os.WNOHANG)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return stat.rsplit(")", 1)[-1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def _signal_targets(pgids: set[int], pids: set[int], sig: int) -> None:
    for pgid in pgids:
        with contextlib.suppress(OSError):
            os.killpg(pgid, sig)
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, sig)


def _wait_until_gone(pgids: set[int], pids: set[int], timeout: float) -> tuple[set[int], set[int]]:
    deadline = _clock() + timeout
    while True:
        live_pids = {pid for pid in pids if _pid_is_alive(pid)}
        live_pgids: set[int] = set()
        for pgid in pgids:
            try:
                os.killpg(pgid, 0)
                live_pgids.add(pgid)
            except ProcessLookupError:
                pass
            except PermissionError:
                live_pgids.add(pgid)
        if (not live_pids and not live_pgids) or _clock() >= deadline:
            return live_pgids, live_pids
        time.sleep(0.02)


class TurnProcessTracker:
    def __init__(self) -> None:
        self.root_pids: set[int] = set()
        self.pids: set[int] = set()
        self.pgids: set[int] = set()

    def _record_pid(self, pid: int) -> None:
        if pid <= 1:
            return
        self.pids.add(pid)
        with contextlib.suppress(OSError):
            pgid = os.getpgid(pid)
            if pgid > 1:
                self.pgids.add(pgid)

    def popen_factory(self, *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = subprocess.Popen(*args, **kwargs)
        self.root_pids.add(proc.pid)
        self._record_pid(proc.pid)
        return proc

    def child_lister(self, root_pid: int) -> dict[int, str] | None:
        commands = descendant_commands(root_pid)
        for pid in commands or ():
            self._record_pid(pid)
        return commands

    def terminate_tracked_processes(self, grace_seconds: float = 0.3) -> None:
        for root_pid in list(self.root_pids):
            with contextlib.suppress(Exception):
                self.child_lister(root_pid)
        own_pid, parent_pid = os.getpid(), os.getppid()
        forbidden_pids = {1, own_pid, parent_pid}
        forbidden_pgids = {1}
        for pid in (own_pid, parent_pid):
            with contextlib.suppress(OSError):
                forbidden_pgids.add(os.getpgid(pid))
        # why: signalling only observed first-try PIDs/PGIDs avoids harming the resolver, caller, or siblings.
        target_pgids = {pgid for pgid in self.pgids if pgid > 1 and pgid not in forbidden_pgids}
        target_pids = {pid for pid in self.pids if pid > 1 and pid not in forbidden_pids}
        if not target_pgids and not target_pids:
            return
        _signal_targets(target_pgids, target_pids, signal.SIGTERM)
        live_pgids, live_pids = _wait_until_gone(target_pgids, target_pids, grace_seconds)
        if live_pgids or live_pids:
            _signal_targets(live_pgids, live_pids, signal.SIGKILL)
            _wait_until_gone(live_pgids, live_pids, 0.3)


def _git_output(args: list[str], repo_dir: str, env: dict[str, str] | None = None) -> str:
    res = run_git(args, cwd=repo_dir, check=False, env=env)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        raise PartialCopyError(f"git {args[0]} failed: {detail}")
    return res.stdout or ""


def uncommitted_resolver_paths(repo_dir: str) -> list[str]:
    status = _git_output(["status", "--porcelain", "-z", "--untracked-files=all", "--no-renames"], repo_dir)
    paths = [record[3:] for record in status.split("\0") if len(record) >= 4]
    ledger_paths = select_ledger_commit_paths(paths)
    return [path for path in paths if path not in ledger_paths]


def committed_paths_since(repo_dir: str, pre_resolver_head: str) -> list[str]:
    if not pre_resolver_head:
        return []
    res = run_git(["diff", "--name-only", pre_resolver_head, "HEAD"], cwd=repo_dir, check=False)
    return [line.strip() for line in (res.stdout or "").splitlines() if line.strip()] if res.returncode == 0 else []


def save_partial_copy(repo_dir: str, iteration: int, paths: list[str]) -> str:
    git_dir = _git_output(["rev-parse", "--absolute-git-dir"], repo_dir).strip()
    if not git_dir:
        raise PartialCopyError("git rev-parse --absolute-git-dir printed nothing")
    partial_dir = os.path.join(git_dir, _PARTIAL_DIR_NAME)
    os.makedirs(partial_dir, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    patch_path = os.path.join(partial_dir, f"iter-{iteration}-try1-{stamp}.patch")
    scratch_index = f"{patch_path}.index"
    # why: a scratch index writes the backup patch without altering the resolver's real index or working tree.
    env = {**os.environ, "GIT_INDEX_FILE": scratch_index}
    diff_args = [
        "diff",
        "--cached",
        "--binary",
        "--no-renames",
        "--no-ext-diff",
        "--no-color",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        f"--output={patch_path}",
        "HEAD",
    ]
    try:
        try:
            _git_output(["read-tree", "HEAD"], repo_dir, env)
            _git_output(["update-index", "--add", "--remove", "--", *paths], repo_dir, env)
            _git_output(diff_args, repo_dir, env)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.remove(scratch_index)
        if not os.path.getsize(patch_path):
            raise PartialCopyError("the uncommitted paths hold no change against HEAD")
        _git_output(["apply", "--check", "--reverse", patch_path], repo_dir)
    except (PartialCopyError, OSError, UnicodeError):
        with contextlib.suppress(FileNotFoundError):
            os.remove(patch_path)
        raise
    return patch_path
