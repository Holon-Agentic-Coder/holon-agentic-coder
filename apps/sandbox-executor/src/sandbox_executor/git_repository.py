from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sandbox_executor.git_object_retry import (
    RetriedOutcome,
    annotated_called_process_error,
    annotated_result,
    as_text,
    lasting_failure_note,
    run_with_object_retry,
    runner_accepts_timeout,
    with_note,
)
from sandbox_executor.git_retry_state import GitProbe, subprocess_probe
from sandbox_executor.redaction import redact_agent_secrets, redact_command

# why: run_git moved out of git.py; keep its original logger name so log filters stay stable
logger = logging.getLogger("sandbox_executor.git")

GitRunnerCallable = Callable[..., subprocess.CompletedProcess[str]]

# why: status rewrites the index under index.lock for minutes under load; a killed status fails a stage, leaks the lock
INDEX_REFRESH_TIMEOUT_SECONDS = 300


class GitCommandError(RuntimeError):
    def __init__(self, returncode: int, cmd: str, stderr: str) -> None:
        self.returncode = returncode
        self.cmd = cmd
        self.stderr = stderr
        super().__init__(f"Git command failed with exit code {returncode}: git {cmd}\n{stderr}")


class UnreadableObjectGitError(GitCommandError):
    def __init__(self, error: GitCommandError, retried: RetriedOutcome[Any]) -> None:
        self.object_id = retried.unreadable_object_id or ""
        self.attempts = retried.attempts
        note = retried.note() or lasting_failure_note(self.object_id, self.attempts)
        super().__init__(error.returncode, error.cmd, with_note(error.stderr, note))
        self.args = (with_note(str(error), note),)


GitRunOutcome = subprocess.CompletedProcess[str] | GitCommandError | subprocess.CalledProcessError


def _settled(cmd: list[str], retried: RetriedOutcome[Any]) -> subprocess.CompletedProcess[str]:
    outcome = retried.outcome
    if isinstance(outcome, GitCommandError | subprocess.CalledProcessError) and retried.landed:
        return subprocess.CompletedProcess(cmd, 0, as_text(getattr(outcome, "output", "")), as_text(outcome.stderr))
    if isinstance(outcome, GitCommandError):
        raise outcome if retried.unreadable_object_id is None else UnreadableObjectGitError(outcome, retried)
    if isinstance(outcome, subprocess.CalledProcessError):
        raise outcome if retried.unreadable_object_id is None else annotated_called_process_error(outcome, retried)
    return annotated_result(retried)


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
    command = ["git", *args]

    def attempt() -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                command,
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

    retried = run_with_object_retry(command, attempt, subprocess_probe(working_dir, env, applied_timeout))
    if check and retried.outcome.returncode != 0 and not retried.landed:
        raise _settled_git_error(args, retried)
    return annotated_result(retried)


def _settled_git_error(args: list[str], retried: RetriedOutcome[subprocess.CompletedProcess[str]]) -> GitCommandError:
    res = retried.outcome
    error = GitCommandError(
        res.returncode, redact_command(args), redact_agent_secrets(res.stderr.strip() or res.stdout.strip())
    )
    return error if retried.unreadable_object_id is None else UnreadableObjectGitError(error, retried)


class GitRepository:
    def __init__(
        self,
        repo_dir: str | Path,
        runner: GitRunnerCallable | None = None,
    ) -> None:
        self.repo_dir = str(repo_dir)
        self._runner = runner
        self._runner_takes_timeout = runner is not None and runner_accepts_timeout(runner)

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

        runner = self._runner
        cmd = ["git", *args] if not (args and args[0] == "git") else list(args)
        options: dict[str, Any] = {"cwd": self.repo_dir, "check": check, "env": env}
        if self._runner_takes_timeout:
            options["timeout"] = timeout

        def attempt() -> GitRunOutcome:
            try:
                return runner(cmd, **options)
            except (GitCommandError, subprocess.CalledProcessError) as error:
                return error

        def read(probe_cmd: list[str]) -> subprocess.CompletedProcess[str] | None:
            try:
                return runner(probe_cmd, **{**options, "check": False})
            except (GitCommandError, subprocess.CalledProcessError):
                return None

        return _settled(cmd, run_with_object_retry(cmd, attempt, GitProbe(read, self.repo_dir)))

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
