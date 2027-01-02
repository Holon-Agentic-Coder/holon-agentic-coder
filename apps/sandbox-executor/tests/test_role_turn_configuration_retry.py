from __future__ import annotations

import subprocess
from argparse import Namespace
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.configuration_read_retry import (
    CONFIGURATION_READ_ERROR,
    only_reads,
    run_read_with_configuration_retry,
)
from sandbox_executor.entrypoint import (
    conflict_resolver_verify,
    planner_command,
    review_loop,
    review_loop_commit_status,
    review_loop_verify,
    saved_fix_check,
)
from sandbox_executor.entrypoint.execution_workspace import validate_mounted_workspace
from sandbox_executor.entrypoint.executor import seams
from sandbox_executor.entrypoint.rejected_attempt import uncommitted_diff
from sandbox_executor.git_repository import GitRepository, run_git
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.review_ensemble_copy import CopyConfig, prepare_reviewer_copy
from sandbox_executor.review_request import ReviewRequest

from tests.flow.sleep_patch import scoped_sleep_patch
from tests.test_resolver_test_repair import BRANCH, Resolver, edits
from tests.test_resolver_test_repair import resolver as resolver

BRANCH_READ = "git symbolic-ref --short -q HEAD"
HEAD_READ = "git rev-parse HEAD"
CHANGES_READ = "git status --porcelain --untracked-files=all -- ."
SELECTION_READ = "git status --porcelain -z --untracked-files=all --no-renames"
USED_UP = f"{CONFIGURATION_READ_ERROR} (3 attempts, waited 20s between them)"


class BrokenConfiguration:
    def __init__(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.config = repo / ".git" / "config"
        self.saved = repo / ".git" / "config.saved"
        self.waits: list[float] = []
        self.commands: list[str] = []
        self.wanted = ""
        self.skipped = 0
        self.returns = True
        real_run = subprocess.run

        def run(command: Any, *args: Any, **options: Any) -> subprocess.CompletedProcess[Any]:
            line = " ".join(map(str, command)) if isinstance(command, (list, tuple)) else str(command)
            self.commands.append(line)
            if self.wanted and line.startswith(self.wanted):
                if self.skipped:
                    self.skipped -= 1
                else:
                    self.wanted = ""
                    self.break_now()
            return real_run(command, *args, **options)

        monkeypatch.setattr(subprocess, "run", run)

    def break_now(self) -> None:
        # why: real git gives the text of the stops when the file is there but cannot be read as one
        self.config.rename(self.saved)
        self.config.mkdir()

    def restore(self) -> None:
        if self.saved.exists():
            self.config.rmdir()
            self.saved.rename(self.config)

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        if self.returns:
            self.restore()


@pytest.fixture
def broken(resolver: Resolver, monkeypatch: pytest.MonkeyPatch) -> Iterator[BrokenConfiguration]:
    configuration = BrokenConfiguration(resolver.repo, monkeypatch)
    with scoped_sleep_patch("sandbox_executor.configuration_read_retry", configuration.sleep):
        yield configuration
    configuration.restore()


def _fix_then_break(broken: BrokenConfiguration, command: str, skipped: int = 0) -> Callable[[Path], Any]:
    def turn(repo: Path) -> Any:
        broken.wanted, broken.skipped = command, skipped
        return edits("fixed\n")(repo)

    return turn


def _is_committed(resolver: Resolver) -> bool:
    return run_git(["show", "HEAD:app.py"], cwd=str(resolver.repo)).stdout == "fixed\n"


@pytest.mark.parametrize(
    ("command", "skipped"),
    [(BRANCH_READ, 0), (HEAD_READ, 0), (CHANGES_READ, 0), (SELECTION_READ, 0), (CHANGES_READ, 1), (HEAD_READ, 1)],
    ids=["branch", "head", "changes", "test selection", "changes to stage", "head of the commit"],
)
def test_a_read_after_the_resolver_turn_is_tried_again_and_the_fix_is_committed(
    resolver: Resolver, broken: BrokenConfiguration, capsys: Any, command: str, skipped: int
) -> None:
    outcome = resolver.run(_fix_then_break(broken, command, skipped))

    assert (outcome["exit_code"], outcome["error"]) == (0, None)
    assert (broken.wanted, broken.waits) == ("", [5.0])
    assert _is_committed(resolver)
    log = capsys.readouterr().err
    assert "git failed on attempt 1" in log and CONFIGURATION_READ_ERROR in log


@pytest.mark.parametrize(
    ("command", "waits"),
    [
        (BRANCH_READ, [5.0, 15.0, 5.0, 15.0]),
        (HEAD_READ, [5.0, 15.0]),
        (CHANGES_READ, [5.0, 15.0]),
        (SELECTION_READ, [5.0, 15.0]),
    ],
    ids=["branch", "head", "changes", "test selection"],
)
def test_an_error_that_stays_names_the_text_of_git_and_keeps_the_fix_uncommitted(
    resolver: Resolver, broken: BrokenConfiguration, command: str, waits: list[float]
) -> None:
    broken.returns = False

    outcome = resolver.run(_fix_then_break(broken, command))
    broken.restore()

    assert outcome["exit_code"] == 1
    assert outcome["error"].startswith("Resolver ")
    assert USED_UP in outcome["error"]
    assert broken.waits == waits
    assert (resolver.repo / "app.py").read_text(encoding="utf-8") == "fixed\n"
    resolver.assert_nothing_committed()


def test_another_error_of_git_stops_at_the_first_answer(resolver: Resolver, broken: BrokenConfiguration) -> None:
    def corrupt_index(repo: Path) -> Any:
        (repo / ".git" / "index").write_bytes(b"not an index")
        return edits("fixed\n")(repo)

    outcome = resolver.run(corrupt_index)

    assert (outcome["exit_code"], broken.waits) == (1, [])
    assert "Resolver status failed: " in outcome["error"]
    assert sum(line.startswith("git status --porcelain -- ") for line in broken.commands) == 1


@pytest.mark.parametrize("command", ["git add -A", "git commit"])
def test_a_command_that_writes_is_not_run_again(resolver: Resolver, broken: BrokenConfiguration, command: str) -> None:
    outcome = resolver.run(_fix_then_break(broken, command))
    broken.restore()

    assert (outcome["exit_code"], broken.waits) == (1, [])
    assert CONFIGURATION_READ_ERROR in outcome["error"]
    assert sum(line.startswith(command) for line in broken.commands) == 1
    assert not _is_committed(resolver)


@pytest.mark.parametrize(
    "run",
    [
        review_loop._prepare.run_cmd,
        planner_command.run_cmd,
        conflict_resolver_verify.run_cmd,
        seams.run_cmd,
        lambda command, cwd: run_git(command[1:], cwd=cwd),
    ],
    ids=["review", "planner", "conflict resolver", "executor", "run_git"],
)
def test_the_command_runner_of_each_role_tries_a_read_again(
    resolver: Resolver, broken: BrokenConfiguration, run: Callable[..., subprocess.CompletedProcess[str]]
) -> None:
    broken.wanted = HEAD_READ

    assert run(["git", "rev-parse", "HEAD"], cwd=str(resolver.repo)).stdout.strip() == resolver.base
    assert broken.waits == [5.0]


def test_the_executor_looks_up_the_safe_directories_again_before_a_command_that_writes(
    resolver: Resolver, broken: BrokenConfiguration
) -> None:
    broken.wanted = "git -c safe.directory="

    assert seams.run_cmd(["git", "add", "app.py"], cwd=str(resolver.repo)).returncode == 0
    assert broken.waits == [5.0]


def test_the_executor_waits_no_longer_than_one_retry(resolver: Resolver, broken: BrokenConfiguration) -> None:
    broken.returns = False
    broken.break_now()

    answer = seams.run_cmd(["git", "rev-parse", "HEAD"], cwd=str(resolver.repo), check=False)

    assert answer.stderr.endswith(USED_UP)
    assert broken.waits == [5.0, 15.0]


@pytest.mark.parametrize("runner", [None, seams.run_cmd], ids=["run_git", "executor"])
def test_the_start_check_of_the_workspace_waits_no_longer_than_one_retry(
    resolver: Resolver, broken: BrokenConfiguration, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner: Any
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    broken.returns = False
    broken.break_now()
    repository = GitRepository(str(resolver.repo), runner=runner)

    with (
        scoped_sleep_patch("sandbox_executor.entrypoint.execution_workspace", broken.sleep),
        pytest.raises(RuntimeError, match=r"\(3 attempts, waited 20s between them\)"),
    ):
        validate_mounted_workspace(repository, str(resolver.repo), BRANCH)
    assert broken.waits == [5.0, 15.0]


def test_a_reviewer_copy_waits_no_longer_than_its_own_retry(
    resolver: Resolver, broken: BrokenConfiguration, tmp_path: Path
) -> None:
    broken.returns = False
    broken.break_now()
    request = ReviewRequest(str(resolver.repo), resolver.base, "", "", "", "", 1)

    with pytest.raises(RuntimeError, match="copy failed after 3 attempts"):
        prepare_reviewer_copy(request, str(tmp_path / "copy"), config=CopyConfig(sleep=broken.sleep))
    assert broken.waits == [5.0, 15.0]


def test_the_saved_patch_of_a_rejected_attempt_is_read_again(resolver: Resolver, broken: BrokenConfiguration) -> None:
    (resolver.repo / "app.py").write_text("fixed\n", encoding="utf-8")
    broken.break_now()

    assert "+fixed" in (uncommitted_diff(str(resolver.repo)) or "")
    assert broken.waits == [5.0]


def test_unread_changes_are_no_empty_test_selection(resolver: Resolver, broken: BrokenConfiguration) -> None:
    broken.returns = False
    broken.break_now()

    with pytest.raises(RuntimeError, match="git status failed while the changed files were listed"):
        review_loop_verify._changed_worktree_paths(str(resolver.repo), review_loop.run_cmd)


def test_the_check_of_a_saved_fix_names_unread_changes(
    resolver: Resolver, broken: BrokenConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken.returns = False
    broken.wanted = "git status"
    monkeypatch.setattr(review_loop, "_build_resolver_outcome", lambda *given: {"error": given[-1].error})
    args = Namespace(findings_file=None, result_file=None, iteration=1, target=BRANCH, targeted_review_tests=True)

    outcome = saved_fix_check._check_saved_fix(args, str(resolver.repo), BRANCH)

    assert outcome["error"] == saved_fix_check.UNREAD_CHANGES_ERROR


def test_a_budget_file_git_could_not_look_up_is_not_removed(resolver: Resolver, broken: BrokenConfiguration) -> None:
    budget = resolver.repo / MODULE_BUDGET_CONFIG
    budget.parent.mkdir(parents=True)
    budget.write_text("{}\n", encoding="utf-8")
    broken.returns = False
    broken.wanted = "git cat-file"

    refusal = review_loop_commit_status.restore_budget_config_checked(
        str(resolver.repo), {}, review_loop.run_cmd, lambda _message: None
    )

    assert refusal is not None and refusal.startswith("Resolver budget check failed: ")
    assert budget.exists()


def test_a_retry_around_a_retry_adds_no_attempts(resolver: Resolver, broken: BrokenConfiguration) -> None:
    broken.returns = False
    broken.break_now()

    command = ["git", "rev-parse", "HEAD"]

    answer = run_read_with_configuration_retry(
        command, lambda: review_loop._prepare.run_cmd(command, cwd=str(resolver.repo), check=False)
    )

    assert answer.stderr.endswith(USED_UP)
    assert broken.waits == [5.0, 15.0]


def test_an_answer_in_bytes_stays_in_bytes(broken: BrokenConfiguration) -> None:
    command = ["git", "rev-parse", "HEAD"]
    unread = subprocess.CompletedProcess(command, 128, b"", f"fatal: {CONFIGURATION_READ_ERROR}\n".encode())

    answer = run_read_with_configuration_retry(command, lambda: unread)

    assert (answer.returncode, answer.stderr) == (128, f"fatal: {USED_UP}".encode())


@pytest.mark.parametrize(
    ("command", "reads"),
    [
        ("git status --porcelain", True),
        ("git -c safe.directory=/repo rev-parse HEAD", True),
        ("git symbolic-ref --short -q HEAD", True),
        ("git symbolic-ref HEAD refs/heads/x", False),
        ("git symbolic-ref -d HEAD", False),
        ("git config --file /repo/config --bool core.bare", True),
        ("git config --local --get-all safe.directory", True),
        ("git config user.name x", False),
        ("git config --global --add safe.directory /repo", False),
        ("git config --unset user.name", False),
        ("git config --global edit", False),
        ("git show-ref --exclude-existing", False),
        ("git for-each-ref refs/heads", True),
        ("git reflog show HEAD", True),
        ("git reflog expire --all", False),
        ("git worktree list --porcelain", True),
        ("git worktree prune", False),
        ("git remote get-url origin", True),
        ("git remote set-url origin x", False),
        ("git cat-file --batch", False),
        ("git add -A", False),
        ("git commit -m x", False),
        ("git push origin x", False),
        ("git reset --soft HEAD", False),
        ("uv run pytest", False),
    ],
)
def test_only_commands_known_to_read_are_tried_again(command: str, reads: bool) -> None:
    assert only_reads(command.split()) is reads
