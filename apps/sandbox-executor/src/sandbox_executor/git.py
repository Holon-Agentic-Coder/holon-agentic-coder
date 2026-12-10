from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from pathlib import Path

from sandbox_executor.git_paths import (
    _BINARY_DIFF_COUNT as _BINARY_DIFF_COUNT,
)
from sandbox_executor.git_paths import (
    EMPTY_DIFF_EXCLUDES as EMPTY_DIFF_EXCLUDES,
)
from sandbox_executor.git_paths import (
    EMPTY_DIFF_FAILURE_REASON as EMPTY_DIFF_FAILURE_REASON,
)
from sandbox_executor.git_paths import (
    EMPTY_DIFF_STATUS as EMPTY_DIFF_STATUS,
)
from sandbox_executor.git_paths import (
    METADATA_PATH_PREFIXES as METADATA_PATH_PREFIXES,
)
from sandbox_executor.git_paths import (
    _is_excluded as _is_excluded,
)
from sandbox_executor.git_paths import (
    _parse_numstat_counts as _parse_numstat_counts,
)
from sandbox_executor.git_paths import (
    empty_diff_summary as empty_diff_summary,
)
from sandbox_executor.git_paths import (
    is_generated_path as is_generated_path,
)
from sandbox_executor.git_paths import (
    is_metadata_path as is_metadata_path,
)
from sandbox_executor.git_paths import (
    parse_numstat as parse_numstat,
)
from sandbox_executor.redaction import redact_agent_secrets, redact_command

logger = logging.getLogger(__name__)

GitRunnerCallable = Callable[..., subprocess.CompletedProcess[str]]

# why: git status refreshes and rewrites the whole index under index.lock; under host load on a mounted worktree that
# takes minutes, and a status killed at its timeout fails the stage and leaves the lock behind.
INDEX_REFRESH_TIMEOUT_SECONDS = 300


class GitCommandError(RuntimeError):
    def __init__(self, returncode: int, cmd: str, stderr: str) -> None:
        self.returncode = returncode
        self.cmd = cmd
        self.stderr = stderr
        super().__init__(f"Git command failed with exit code {returncode}: git {cmd}\n{stderr}")


def run_git(
    args: list[str],
    cwd: str | None = None,
    check: bool = True,
    timeout: int | None = 60,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    working_dir = cwd or "."
    applied_timeout = (
        max(timeout, INDEX_REFRESH_TIMEOUT_SECONDS) if timeout is not None and args[:1] == ["status"] else timeout
    )
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=working_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=applied_timeout,
        )
    except subprocess.TimeoutExpired as exc:
        cmd_str = redact_command(args)
        logger.error(f"Git command timed out after {applied_timeout}s: git {cmd_str}")
        raise TimeoutError(f"Git command timed out after {applied_timeout}s: git {cmd_str}") from exc

    if check and res.returncode != 0:
        err = redact_agent_secrets(res.stderr.strip() or res.stdout.strip())
        cmd_str = redact_command(args)
        raise GitCommandError(res.returncode, cmd_str, err)

    return res


class GitRepository:
    def __init__(
        self,
        repo_dir: str | Path,
        runner: GitRunnerCallable | None = None,
    ) -> None:
        self.repo_dir = str(repo_dir)
        self._runner = runner

    def run(
        self,
        args: list[str],
        check: bool = True,
        timeout: int | None = 60,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if self._runner is None or self._runner is run_git:
            clean_args = args[1:] if args and args[0] == "git" else args
            return run_git(clean_args, cwd=self.repo_dir, check=check, timeout=timeout, env=env)

        cmd = ["git", *args] if not (args and args[0] == "git") else list(args)
        try:
            return self._runner(cmd, cwd=self.repo_dir, check=check, timeout=timeout, env=env)
        except TypeError:
            return self._runner(cmd, cwd=self.repo_dir, check=check, env=env)

    def rev_parse(
        self,
        *args: str,
        verify: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        cmd_args = ["rev-parse"]
        if verify:
            cmd_args.append("--verify")
        if args:
            cmd_args.extend(args)
        else:
            cmd_args.append("HEAD")
        return self.run(cmd_args, check=check)

    def current_branch(self) -> str | None:
        res = self.run(["symbolic-ref", "--short", "HEAD"], check=False)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
        return None

    def status_porcelain(self, untracked: str = "all") -> str:
        args = ["status", "--porcelain"]
        if untracked:
            args.append(f"--untracked-files={untracked}")
        res = self.run(args, check=False)
        return res.stdout.strip()

    def is_clean(self) -> bool:
        return not bool(self.status_porcelain())

    def add(
        self,
        paths: list[str] | str | None = None,
        all_files: bool = False,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        args = ["add"]
        if all_files:
            args.append("-A")
        if paths:
            path_list = [paths] if isinstance(paths, str) else list(paths)
            args.extend(path_list)
        return self.run(args, check=check)

    def commit(
        self,
        message: str,
        allow_empty: bool = False,
        author: str | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        args = ["commit", "-m", message]
        if allow_empty:
            args.append("--allow-empty")
        if author:
            args.extend(["--author", author])
        return self.run(args, check=check)

    def push(
        self,
        remote: str = "origin",
        branch: str | None = None,
        set_upstream: bool = False,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        args = ["push"]
        if set_upstream:
            args.append("-u")
        args.append(remote)
        if branch:
            args.append(branch)
        return self.run(args, check=check)

    def fetch(
        self,
        remote: str = "origin",
        branch: str | None = None,
        *extra: str,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        args = ["fetch", *extra, remote]
        if branch:
            args.append(branch)
        return self.run(args, check=check)

    def checkout(
        self,
        target: str,
        create: bool = False,
        force: bool = False,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        args = ["checkout"]
        if force:
            args.append("-f")
        if create:
            args.extend(["-b", target])
        else:
            args.append(target)
        return self.run(args, check=check)

    def merge_base(
        self,
        ref1: str,
        ref2: str,
        is_ancestor: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        args = ["merge-base"]
        if is_ancestor:
            args.extend(["--is-ancestor", ref1, ref2])
        else:
            args.extend([ref1, ref2])
        return self.run(args, check=check)

    def merge(
        self,
        target: str,
        no_commit: bool = False,
        no_ff: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        args = ["merge", target]
        if no_commit:
            args.append("--no-commit")
        if no_ff:
            args.append("--no-ff")
        return self.run(args, check=check)

    def rebase_onto(
        self,
        newbase: str,
        upstream: str,
        branch: str | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        args = ["rebase", "--onto", newbase, upstream]
        if branch:
            args.append(branch)
        return self.run(args, check=check)

    def config(
        self,
        key: str,
        value: str | None = None,
        local: bool = True,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        args = ["config"]
        if local:
            args.append("--local")
        args.append(key)
        if value is not None:
            args.append(value)
        return self.run(args, check=check)

    def reset(
        self,
        target: str | None = None,
        *paths: str,
        hard: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        args = ["reset"]
        if hard:
            args.append("--hard")
        else:
            args.append("-q")
        if target:
            args.append(target)
        if paths:
            args.extend(paths)
        return self.run(args, check=check)

    def clean(
        self,
        force: bool = True,
        directories: bool = True,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        args = ["clean"]
        flags = ""
        if force:
            flags += "f"
        if directories:
            flags += "d"
        if flags:
            args.append(f"-{flags}")
        return self.run(args, check=check)

    def diff(
        self,
        *args: str,
        cached: bool = False,
        quiet: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        cmd_args = ["diff"]
        if cached:
            cmd_args.append("--cached")
        if quiet:
            cmd_args.append("--quiet")
        cmd_args.extend(args)
        return self.run(cmd_args, check=check)


def get_diff_numstat(repo_dir: str, base_ref: str, head_ref: str) -> list[tuple[int, int, str]]:
    res = GitRepository(repo_dir).diff("--numstat", base_ref, head_ref, check=False)
    if res.returncode != 0:
        logger.debug(f"get_diff_numstat failed between {base_ref} and {head_ref}: {res.stderr}")
        return []
    return parse_numstat(res.stdout)


def resolve_ref(repo_dir: str, ref: str) -> str | None:
    if not ref or not ref.strip():
        return None

    clean_ref = ref.strip()
    res = GitRepository(repo_dir).rev_parse(clean_ref, verify=True, check=False)
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return None


def branch_exists(repo_dir: str, branch_name: str, check_remote: bool = True) -> bool:
    clean_name = branch_name.strip()
    if not clean_name:
        return False

    if resolve_ref(repo_dir, f"refs/heads/{clean_name}") is not None:
        return True

    if resolve_ref(repo_dir, clean_name) is not None:
        return True

    if check_remote:
        remote_ref = f"origin/{clean_name}" if not clean_name.startswith("origin/") else clean_name
        if resolve_ref(repo_dir, f"refs/remotes/{remote_ref}") is not None:
            return True
        if resolve_ref(repo_dir, remote_ref) is not None:
            return True

    return False


GitRunner = Callable[[list[str]], str]
_NAME_ONLY_ARGS: tuple[str, ...] = ("--name-only", "--no-renames", "-z")


def _repo_stdout_runner(repo_dir: str) -> GitRunner:
    def _run(args: list[str]) -> str:
        return GitRepository(repo_dir).run(args).stdout

    return _run


def changed_paths(
    repo_dir: str,
    base: str,
    head: str | None = None,
    exclude: tuple[str, ...] = EMPTY_DIFF_EXCLUDES,
    git_runner: GitRunner | None = None,
) -> list[str]:
    git = git_runner or _repo_stdout_runner(repo_dir)
    if head:
        net_changed = set(git(["diff", *_NAME_ONLY_ARGS, f"{base}...{head}"]).split("\0"))
        own_log = git(["log", "--first-parent", "--no-merges", *_NAME_ONLY_ARGS, "--format=", f"{base}..{head}"])
        first_parent_own_paths = {entry.strip("\n") for entry in own_log.split("\0")}
        raw = list(net_changed & first_parent_own_paths)
    else:
        working_tree_changed = git(["diff", *_NAME_ONLY_ARGS, base, "--"]).split("\0")
        untracked_paths = git(["ls-files", "--others", "--exclude-standard", "-z"]).split("\0")
        raw = working_tree_changed + untracked_paths
    return sorted({p for p in raw if p and not _is_excluded(p, exclude)})


def net_changed_paths(
    repo_dir: str,
    base: str,
    head: str,
    exclude: tuple[str, ...] = EMPTY_DIFF_EXCLUDES,
    git_runner: GitRunner | None = None,
) -> list[str]:
    git = git_runner or _repo_stdout_runner(repo_dir)
    raw = git(["diff", *_NAME_ONLY_ARGS, base, head]).split("\0")
    return sorted({p for p in raw if p and not _is_excluded(p, exclude)})


def has_effective_diff(
    repo_dir: str,
    base: str,
    head: str | None = None,
    exclude: tuple[str, ...] = EMPTY_DIFF_EXCLUDES,
    git_runner: GitRunner | None = None,
) -> bool:
    return bool(changed_paths(repo_dir, base, head=head, exclude=exclude, git_runner=git_runner))
