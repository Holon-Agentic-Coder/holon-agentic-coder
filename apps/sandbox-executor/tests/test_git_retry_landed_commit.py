from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from sandbox_executor.git_retry_proof import decide_retry, record_before_first_run
from sandbox_executor.git_retry_state import subprocess_probe

from tests.git_retry_repos import (
    ObjectModes,
    RetriedGit,
    commit_count,
    commit_file,
    head_or_nothing,
    hooks_directory,
    install_hook,
    loose_object,
    object_id,
    plain_repository,
    recorded_waits,
    restored_object_modes,
    skip_for_root,
    skip_unless_denied,
    use_the_hooks_of_each_repository,
)
from tests.process_helpers import checked_git

pytestmark = skip_for_root


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    return recorded_waits(monkeypatch)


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
        return RetriedGit(repo, ["commit", *form.arguments], denied_object=object_id(repo), first_run_is_made=True)
    object_modes.deny_reads(loose_object(repo, form.denied_revision))
    return RetriedGit(repo, ["commit", *form.arguments], stdin=form.stdin)


@pytest.mark.parametrize("form", _FORMS.values(), ids=_FORMS.keys())
def test_a_commit_that_landed_before_its_object_read_failed_is_done_after_one_run(
    tmp_path: Path, object_modes: ObjectModes, form: CommitForm
) -> None:
    repo = plain_repository(tmp_path / "repo", form.versions_before)
    old_head, commits_before = head_or_nothing(repo), commit_count(repo)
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
    assert commit_count(repo) == expected_commits
    assert checked_git(repo, "rev-parse", "HEAD^@").split() == expected_parents


@pytest.mark.parametrize("moves_head", ["git reset -q --soft HEAD~1", "git checkout -q --detach HEAD~1"])
def test_a_head_moved_by_a_hook_before_the_object_read_failed_keeps_the_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, moves_head: str
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = plain_repository(tmp_path / "repo", ("one\n", "two\n", "three\n"))
    older_commit = object_id(repo, "HEAD~1")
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
    assert object_id(repo) == older_commit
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
