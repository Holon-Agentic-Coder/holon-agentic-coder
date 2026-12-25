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


def object_id(repo: Path, revision: str = "HEAD") -> str:
    return checked_git(repo, "rev-parse", "--verify", revision)


def head_or_nothing(repo: Path) -> str:
    answer = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=repo, capture_output=True, text=True, check=False
    )
    return answer.stdout.strip()


def commit_count(repo: Path) -> int:
    return int(checked_git(repo, "rev-list", "--count", "--all"))


def loose_object(repo: Path, revision: str) -> Path:
    name = object_id(repo, revision)
    return Path(
        checked_git(repo, "rev-parse", "--path-format=absolute", "--git-path", f"objects/{name[:2]}/{name[2:]}")
    )


def delete_loose_object(repo: Path, revision: str) -> str:
    name = object_id(repo, revision)
    loose_object(repo, name).unlink()
    return name


class ObjectModes:
    def __init__(self) -> None:
        self._original: dict[Path, int] = {}

    def remember(self, path: Path) -> Path:
        self._original.setdefault(path, stat.S_IMODE(path.stat().st_mode))
        return path

    def deny_reads(self, path: Path) -> None:
        self.remember(path).chmod(0o000)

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


def recorded_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", WaitBudget())
    monkeypatch.setattr(git_object_retry, "wait_before_retry", recorded.append)
    return recorded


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
    denied_object: str = ""
    first_run_is_made: bool = False
    beside_first_run: Callable[[], object] | None = None
    stdin: str | None = None
    env: Mapping[str, str] | None = None
    outcomes: list[subprocess.CompletedProcess[str]] = field(default_factory=list)

    @property
    def command(self) -> list[str]:
        return ["git", *self.arguments]

    def _run_git(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.command, cwd=self.cwd, env=self.env, input=self.stdin, capture_output=True, text=True, check=False
        )

    def _first_outcome_replaced(self) -> subprocess.CompletedProcess[str]:
        if self.first_run_is_made:
            made = self._run_git()
            assert made.returncode == 0, made.stderr
        if self.beside_first_run is not None:
            self.beside_first_run()
        return denied_outcome(self.command, self.denied_object)

    def attempt(self, *_held_input: str) -> subprocess.CompletedProcess[str]:
        is_replaced = bool(self.denied_object) and not self.outcomes
        outcome = self._first_outcome_replaced() if is_replaced else self._run_git()
        self.outcomes.append(outcome)
        return outcome

    def run(self, input_is_held: bool = False) -> subprocess.CompletedProcess[str]:
        probe = subprocess_probe(str(self.cwd), self.env)
        held_input = self.stdin if input_is_held else None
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


def count_git_processes(monkeypatch: pytest.MonkeyPatch, directory: Path) -> GitProcessCounter:
    real_git = shutil.which("git")
    assert real_git is not None
    directory.mkdir()
    counter = GitProcessCounter(directory / "started.txt")
    shim = directory / "git"
    shim.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{counter.log}'\nexec '{real_git}' \"$@\"\n", encoding="utf-8"
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(directory), prepend=os.pathsep)
    return counter
