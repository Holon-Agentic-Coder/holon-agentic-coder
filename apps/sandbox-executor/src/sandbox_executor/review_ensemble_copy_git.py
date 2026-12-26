from __future__ import annotations

import subprocess
from collections.abc import Callable

from sandbox_executor.git import GitCommandError
from sandbox_executor.redaction import redact_agent_secrets, redact_command

GitRunner = Callable[..., subprocess.CompletedProcess[str]]


def failed_read(args: list[str], result: subprocess.CompletedProcess[str]) -> GitCommandError:
    words = redact_agent_secrets(result.stderr or "")
    return GitCommandError(result.returncode, redact_command(args), words.strip())


def optional_answer(source: str, args: list[str], git: GitRunner, *, no_answer_code: int) -> str:
    result = git(args, cwd=source, check=False)
    if result.returncode == no_answer_code:
        return ""
    # why: any other code means that git could not read, which must not pass for "there is none"
    if result.returncode != 0:
        raise failed_read(args, result)
    return result.stdout.strip()


def failure_reason(error: Exception) -> str:
    text = str(error)
    # why: a reviewer's failure reason is cut at its end, so git's own words come before a command that lists many refs
    if isinstance(error, GitCommandError) and error.stderr:
        text = f"{error.stderr}\n(exit code {error.returncode} of git {error.cmd})"
    return redact_agent_secrets(text) or type(error).__name__
