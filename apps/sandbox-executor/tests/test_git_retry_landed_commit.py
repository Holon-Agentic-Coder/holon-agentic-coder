from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from sandbox_executor.git_retry_proof import RetryVerdict, decide_retry, record_before_first_run
from sandbox_executor.git_retry_state import subprocess_probe

from tests.git_retry_repos import (
    ObjectModes,
    RetriedGit,
    commit_file,
    head_or_nothing,
    hooks_directory,
    install_hook,
    loose_object,
    plain_repository,
    restored_object_modes,
    skip_for_root,
    skip_unless_denied,
    use_the_hooks_of_each_repository,
)
from tests.process_helpers import checked_git

pytestmark = skip_for_root

_COMMIT_COUNT = ("rev-list", "--count", "--all")
_NEWEST_REFLOG_SUBJECT = ("log", "-g", "-1", "--format=%gs", "HEAD")
_ACTION_NAMED_BY_THE_CALLER = "pull: by the caller"


@pytest.fixture
def object_modes() -> Iterator[ObjectModes]:
    with restored_object_modes() as modes:
        yield modes


@dataclass(frozen=True)
class CommitForm:
    arguments: tuple[str, ...]
    stdin: str | None = None
    input_is_held: bool = False
    versions_before: tuple[str, ...] = ("one\n", "two\n")
    staged: tuple[str, ...] = ("a.txt",)
    denied_revision: str = "HEAD:a.txt"
    amends: bool = False
    is_rewritten_after_staging: bool = False


_FORMS = {
    "message on standard input, held": CommitForm(("-F", "-"), stdin="from input\n", input_is_held=True),
    "message on standard input, not held": CommitForm(("-F", "-"), stdin="from input\n"),
    "all tracked changes": CommitForm(("-a", "-m", "x"), staged=()),
    "amend": CommitForm(("--amend", "-m", "x"), denied_revision="HEAD~1:a.txt", amends=True),
    # why: a first commit reads its staged file from the object store only when the work tree copy differs from it
    "first commit": CommitForm(
        ("-m", "x"), versions_before=(), denied_revision=":a.txt", is_rewritten_after_staging=True
    ),
    "allow empty, first outcome replaced": CommitForm(("--allow-empty", "-m", "x"), staged=(), denied_revision=""),
    "named path beside another staged change": CommitForm(("-m", "x", "--", "a.txt"), staged=("b.txt",)),
}


def _commit_about_to_fail_after_landing(repo: Path, form: CommitForm, object_modes: ObjectModes) -> RetriedGit:
    is_replaced = not form.denied_revision
    if not is_replaced:
        (repo / "a.txt").write_text("changed\n", encoding="utf-8")
        (repo / "b.txt").write_text("beside\n", encoding="utf-8")
    for path in form.staged:
        checked_git(repo, "add", "--", path)
    if form.is_rewritten_after_staging:
        (repo / "a.txt").write_text("not staged, and longer\n", encoding="utf-8")
    if is_replaced:
        return RetriedGit(repo, ["commit", *form.arguments], first_read_is_denied=True, first_run_is_made=True)
    object_modes.remember(loose_object(repo, form.denied_revision)).chmod(0o000)
    return RetriedGit(repo, ["commit", *form.arguments], stdin=form.stdin)


@pytest.mark.parametrize("form", _FORMS.values(), ids=_FORMS.keys())
def test_a_commit_that_landed_before_its_object_read_failed_is_done_after_one_run(
    tmp_path: Path, object_modes: ObjectModes, form: CommitForm
) -> None:
    repo = plain_repository(tmp_path / "repo", form.versions_before)
    old_head, commits_before = head_or_nothing(repo), int(checked_git(repo, *_COMMIT_COUNT))
    parents_of_old_head = checked_git(repo, "rev-parse", "HEAD^@").split() if old_head else []
    commit = _commit_about_to_fail_after_landing(repo, form, object_modes)
    result = commit.run(form.input_is_held)
    skip_unless_denied(commit.outcomes[0], "the version of the file that the commit summary reads")
    assert commit.outcomes[0].returncode != 0
    assert head_or_nothing(repo) not in ("", old_head)
    assert (result.returncode, len(commit.outcomes)) == (0, 1)
    if form.amends:
        expected_commits, expected_parents = commits_before, parents_of_old_head
    else:
        expected_commits, expected_parents = commits_before + 1, [old_head] if old_head else []
    assert int(checked_git(repo, *_COMMIT_COUNT)) == expected_commits
    assert checked_git(repo, "rev-parse", "HEAD^@").split() == expected_parents


@pytest.mark.parametrize("moves_head", ["git reset -q --soft HEAD~1", "git checkout -q --detach HEAD~1"])
def test_a_head_moved_by_a_hook_before_the_object_read_failed_keeps_the_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, moves_head: str
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = plain_repository(tmp_path / "repo", ("one\n", "two\n", "three\n"))
    older_commit = checked_git(repo, "rev-parse", "HEAD~1")
    read_by_the_commit = [
        object_modes.remember(loose_object(repo, revision)) for revision in ("HEAD^{tree}", "HEAD~1^{tree}")
    ]
    hook_runs = tmp_path / "hook-runs.txt"
    denials = [f"chmod 000 '{path}'" for path in read_by_the_commit]
    install_hook(hooks_directory(repo), "pre-commit", [f"echo run >> '{hook_runs}'", moves_head, *denials])
    (repo / "b.txt").write_text("beside\n", encoding="utf-8")
    checked_git(repo, "add", "--", "b.txt")
    commit = RetriedGit(repo, ["commit", "-m", "x"])
    result = commit.run()
    skip_unless_denied(commit.outcomes[0], "the root tree the commit reads after its hook")
    assert checked_git(repo, "rev-parse", "HEAD") == older_commit
    assert hook_runs.read_text(encoding="utf-8").splitlines() == ["run"]
    assert len(commit.outcomes) == 1
    assert result.returncode == commit.outcomes[0].returncode != 0
    assert "not run again: the first run changed HEAD" in result.stderr.splitlines()[0]


def test_a_newest_commit_whose_parent_is_not_the_recorded_head_is_not_reported_as_done(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo")
    command = ["git", "commit", "-m", "x"]
    probe = subprocess_probe(str(repo), None)
    before = record_before_first_run(command, probe, False)
    commit_file(repo, "a.txt", "two\n")
    commit_file(repo, "a.txt", "three\n")
    verdict = decide_retry(command, before, probe)
    assert (verdict.run_again, verdict.commit_landed) == (False, False)
    assert verdict.reason.startswith("the first run changed HEAD")


def _stopped(repo: Path, *stopping: str) -> None:
    stopped = subprocess.run(["git", *stopping], cwd=repo, capture_output=True, text=True, check=False)
    assert stopped.returncode != 0, stopped.stdout


def _commit_concluding_a_cherry_pick(repo: Path) -> list[str]:
    checked_git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    commit_file(repo, "a.txt", "side\n", "picked")
    checked_git(repo, "checkout", "-q", "main")
    _stopped(repo, "cherry-pick", "side")
    (repo / "a.txt").write_text("resolved\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    return ["commit", "--no-edit"]


def _commit_keeping_an_empty_pick_of_a_rebase(repo: Path) -> list[str]:
    checked_git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    commit_file(repo, "a.txt", "two\n", "same change")
    _stopped(repo, "rebase", "--empty=stop", "--reapply-cherry-picks", "main")
    return ["commit", "--allow-empty", "-m", "kept empty"]


_COMMITS_INSIDE_ANOTHER_COMMAND: dict[str, Callable[[Path], list[str]]] = {
    "commit (cherry-pick): picked": _commit_concluding_a_cherry_pick,
    "commit (rebase): kept empty": _commit_keeping_an_empty_pick_of_a_rebase,
}


@pytest.mark.parametrize("logged", _COMMITS_INSIDE_ANOTHER_COMMAND)
def test_a_commit_that_landed_inside_a_stopped_cherry_pick_or_rebase_is_done_after_one_run(
    tmp_path: Path, logged: str
) -> None:
    repo = plain_repository(tmp_path / "repo", ("one\n", "two\n"))
    arguments = _COMMITS_INSIDE_ANOTHER_COMMAND[logged](repo)
    old_head = checked_git(repo, "rev-parse", "HEAD")
    commit = RetriedGit(repo, arguments, first_read_is_denied=True, first_run_is_made=True)
    result = commit.run()
    assert checked_git(repo, *_NEWEST_REFLOG_SUBJECT) == logged
    assert checked_git(repo, "rev-parse", "HEAD^@").split() == [old_head]
    assert (result.returncode, len(commit.outcomes)) == (0, 1)


@pytest.mark.parametrize(
    ("arguments", "logged"),
    [
        (["commit", "--allow-empty", "-m", "a\tb  c \n\nbody"], f"{_ACTION_NAMED_BY_THE_CALLER}: a b c"),
        (["commit", "--amend", "-m", "amended"], f"{_ACTION_NAMED_BY_THE_CALLER}: amended"),
    ],
    ids=["commit", "amend"],
)
def test_a_commit_that_landed_under_a_reflog_action_named_by_the_caller_is_done_after_one_run(
    tmp_path: Path, arguments: list[str], logged: str
) -> None:
    repo = plain_repository(tmp_path / "repo", ("one\n", "two\n"))
    old_head = checked_git(repo, "rev-parse", "HEAD")
    named_by_the_caller = {**os.environ, "GIT_REFLOG_ACTION": _ACTION_NAMED_BY_THE_CALLER}
    commit = RetriedGit(repo, arguments, first_read_is_denied=True, first_run_is_made=True, env=named_by_the_caller)
    result = commit.run()
    assert checked_git(repo, *_NEWEST_REFLOG_SUBJECT) == logged
    assert checked_git(repo, "rev-parse", "HEAD") != old_head
    assert (result.returncode, len(commit.outcomes)) == (0, 1)


def _verdict_after(repo: Path, environment: dict[str, str], *moving_head: str) -> RetryVerdict:
    command = ["git", "commit", "-m", "x"]
    probe = subprocess_probe(str(repo), environment)
    before = record_before_first_run(command, probe, False)
    checked_git(repo, *moving_head, env=environment)
    return decide_retry(command, before, probe)


def test_a_reset_to_a_child_under_a_reflog_action_named_by_the_caller_is_not_reported_as_done(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo", ("one\n", "two\n"))
    child = checked_git(repo, "rev-parse", "HEAD")
    checked_git(repo, "reset", "-q", "--hard", "HEAD~1")
    named_by_the_caller = {**os.environ, "GIT_REFLOG_ACTION": _ACTION_NAMED_BY_THE_CALLER}
    verdict = _verdict_after(repo, named_by_the_caller, "reset", "-q", "--soft", child)
    assert checked_git(repo, *_NEWEST_REFLOG_SUBJECT).startswith(f"{_ACTION_NAMED_BY_THE_CALLER}: ")
    assert verdict == RetryVerdict(False, "the first run changed HEAD, a ref")


def test_a_commit_that_landed_in_a_repository_without_a_head_reflog_is_reported_as_done(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo")
    checked_git(repo, "config", "core.logAllRefUpdates", "false")
    # why: git keeps appending to a reflog file that exists, whatever the configuration says
    shutil.rmtree(repo / ".git" / "logs")
    old_head = checked_git(repo, "rev-parse", "HEAD")
    command = ["git", "commit", "--allow-empty", "-m", "x"]
    probe = subprocess_probe(str(repo), None)
    before = record_before_first_run(command, probe, False)
    checked_git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    verdict = decide_retry(command, before, probe)
    assert checked_git(repo, "rev-parse", "HEAD^@").split() == [old_head]
    assert checked_git(repo, *_NEWEST_REFLOG_SUBJECT) == ""
    assert verdict == RetryVerdict(False, commit_landed=True)


def test_failed_reflog_read_does_not_fall_through_to_no_reflog_path(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo")
    command = ["git", "commit", "--allow-empty", "-m", "x"]
    real_probe = subprocess_probe(str(repo), None)
    before = record_before_first_run(command, real_probe, False)
    checked_git(repo, "commit", "-q", "--allow-empty", "-m", "x")

    def failing_reflog_read(cmd: list[str]) -> subprocess.CompletedProcess[str] | None:
        if "log" in cmd and "-g" in cmd:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: failed to read reflog\n")
        return real_probe.read(cmd)

    verdict = decide_retry(command, before, type(real_probe)(failing_reflog_read, real_probe.cwd))
    assert verdict == RetryVerdict(False, "the first run changed HEAD, a ref")
