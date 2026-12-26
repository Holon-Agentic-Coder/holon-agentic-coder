from __future__ import annotations

from typing import Any

from sandbox_executor.git_object_retry import RetriedOutcome, lasting_failure_note, with_note


class GitCommandError(RuntimeError):
    def __init__(self, returncode: int, cmd: str, stderr: str) -> None:
        self.returncode = returncode
        self.cmd = cmd
        self.stderr = stderr
        super().__init__(f"Git command failed with exit code {returncode}: git {cmd}\n{stderr}")


class UnreadableObjectGitError(GitCommandError):
    def __init__(self, error: GitCommandError, retried: RetriedOutcome[Any]) -> None:
        self.object_id = retried.unreadable_object_id or retried.missing_object_id or ""
        self.attempts = retried.attempts
        self.waited_seconds = retried.waited_seconds
        note = retried.note() or lasting_failure_note(self.object_id, self.attempts, self.waited_seconds)
        super().__init__(error.returncode, error.cmd, with_note(error.stderr, note))
        self.args = (with_note(str(error), note),)
