from __future__ import annotations

import os
import shutil
import stat
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.git_object_retry import WaitBudget, run_completed_with_object_retry
from sandbox_executor.git_retry_state import subprocess_probe

from tests.git_global_isolation import isolate_git_global_config
from tests.process_helpers import checked_git

UNREADABLE_LINE = "unable to open loose object"
# why: root reads a mode-000 file, so the Permission denied error cannot be produced
skip_for_root = pytest.mark.skipif(os.geteuid() == 0, reason="root can read a mode-000 loose object")


def commit_file(repo: Path, name: str, content: str, message: str = "change") -> str:
    (repo / name).write_text(content, encoding="utf-8")
    checked_git(repo, "add", "--", name)
    checked_git(repo, "commit", "-q", "-m", message)
    return checked_git(repo, "rev-parse", "HEAD")


def plain_repository(path: Path, versions: Sequence[str] = ("one\n",)) -> Path:
    path.mkdir(parents=True)
    checked_git(path, "init", "-q", "-b", "main")
    for content in versions:
        commit_file(path, "a.txt", content, content.strip())
    return path


def repository_with_reflog_setting(
    path: Path, versions: Sequence[str] = ("one\n",), *, with_reflog: bool = True
) -> Path:
    if with_reflog:
        return plain_repository(path, versions)
    path.mkdir(parents=True)
    checked_git(path, "-c", "core.logAllRefUpdates=false", "init", "-q", "-b", "main")
    checked_git(path, "config", "core.logAllRefUpdates", "false")
    logs = path / ".git" / "logs"
    if logs.exists():
        shutil.rmtree(logs)
    for content in versions:
        commit_file(path, "a.txt", content, content.strip())
    return path


def bare_repository(path: Path, source: Path) -> Path:
    # why: hard links would share the loose object files, and so their modes, with the source repository
    checked_git(source, "clone", "-q", "--bare", "--no-hardlinks", str(source), str(path))
    return path


def linked_worktree(repo: Path, path: Path) -> Path:
    checked_git(repo, "worktree", "add", "-q", "--detach", str(path))
    return path


def clone_with_a_newer_origin(directory: Path) -> Path:
    origin = plain_repository(directory / "origin")
    work = directory / "work"
    checked_git(directory, "clone", "-q", "--no-hardlinks", str(origin), str(work))
    commit_file(origin, "a.txt", "newer\n")
    return work


def head_or_nothing(repo: Path) -> str:
    answer = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=repo, capture_output=True, text=True, check=False
    )
    return answer.stdout.strip()


def loose_object(repo: Path, revision: str) -> Path:
    name = checked_git(repo, "rev-parse", "--verify", revision)
    return Path(
        checked_git(repo, "rev-parse", "--path-format=absolute", "--git-path", f"objects/{name[:2]}/{name[2:]}")
    )


def delete_loose_object(repo: Path, revision: str) -> str:
    name = checked_git(repo, "rev-parse", "--verify", revision)
    loose_object(repo, name).unlink()
    return name


class ObjectModes:
    def __init__(self) -> None:
        self._original: dict[Path, int] = {}

    def remember(self, path: Path) -> Path:
        self._original.setdefault(path, stat.S_IMODE(path.stat().st_mode))
        return path

    def restore(self) -> None:
        for path, mode in self._original.items():
            path.chmod(mode)


@contextmanager
def restored_object_modes() -> Iterator[ObjectModes]:
    modes = ObjectModes()
    try:
        yield modes
    finally:
        modes.restore()


def skip_unless_denied(outcome: subprocess.CompletedProcess[str], what: str) -> None:
    if UNREADABLE_LINE not in outcome.stderr:
        pytest.skip(f"{what} stayed readable for this user, so the denied read was not reproduced")


def use_the_hooks_of_each_repository(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    # why: the suite-wide configuration points core.hooksPath at an empty directory, which hides .git/hooks
    config = isolate_git_global_config(monkeypatch, directory)
    checked_git(directory, "config", "--file", str(config), "--unset", "core.hooksPath")


def hooks_directory(repo: Path) -> Path:
    hooks = Path(checked_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks"))
    hooks.mkdir(exist_ok=True)
    return hooks


def install_hook(hooks: Path, name: str, lines: Sequence[str] = (), executable: bool = True) -> Path:
    hook = hooks / name
    hook.write_text("\n".join(["#!/bin/sh", *lines, ""]), encoding="utf-8")
    hook.chmod(0o755 if executable else 0o644)
    return hook


def denied_outcome(command: Sequence[str], denied_object: str) -> subprocess.CompletedProcess[str]:
    denied = f"error: {UNREADABLE_LINE} {denied_object}: Permission denied\nfatal: unable to read {denied_object}\n"
    return subprocess.CompletedProcess(list(command), 128, "", denied)


@dataclass
class RetriedGit:
    cwd: Path
    arguments: Sequence[str]
    first_read_is_denied: bool = False
    first_run_is_made: bool = False
    beside_first_run: Callable[[], object] | None = None
    stdin: str | None = None
    env: Mapping[str, str] | None = None
    outcomes: list[subprocess.CompletedProcess[str]] = field(default_factory=list)
    waits: list[float] = field(default_factory=list)

    @property
    def command(self) -> list[str]:
        return ["git", *self.arguments]

    def attempt(self, *_held_input: str) -> subprocess.CompletedProcess[str]:
        is_denied = self.first_read_is_denied and not self.outcomes
        outcome = denied_outcome(self.command, head_or_nothing(self.cwd)) if is_denied else None
        if outcome is None or self.first_run_is_made:
            made = subprocess.run(
                self.command, cwd=self.cwd, env=self.env, input=self.stdin, capture_output=True, text=True, check=False
            )
            assert outcome is None or made.returncode == 0, made.stderr
            outcome = outcome or made
        if is_denied and self.beside_first_run is not None:
            self.beside_first_run()
        self.outcomes.append(outcome)
        return outcome

    def run(self, input_is_held: bool = False) -> subprocess.CompletedProcess[str]:
        probe = subprocess_probe(str(self.cwd), self.env)
        held_input = self.stdin if input_is_held else None
        with pytest.MonkeyPatch.context() as without_waiting:
            without_waiting.setattr(git_object_retry, "retry_wait_budget", WaitBudget())
            without_waiting.setattr(git_object_retry, "wait_before_retry", self.waits.append)
            return run_completed_with_object_retry(self.command, self.attempt, probe, stdin_text=held_input)


# why: the suite's network guard resolves a named remote with this read before each fetch; no counted code starts it
_STARTED_BY_THE_NETWORK_GUARD = "ls-remote --get-url "


@dataclass(frozen=True)
class GitProcessCounter:
    log: Path

    def started(self) -> list[str]:
        lines = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return [line for line in lines if not line.startswith(_STARTED_BY_THE_NETWORK_GUARD)]

    def started_by(self, run: Callable[[], object]) -> list[str]:
        already_started = len(self.started())
        run()
        return self.started()[already_started:]
