from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.git_retry_repos import (
    ObjectModes,
    RetriedGit,
    commit_file,
    head_or_nothing,
    hooks_directory,
    install_hook,
    loose_object,
    repository_with_reflog_setting,
    restored_object_modes,
    skip_for_root,
    skip_unless_denied,
    use_the_hooks_of_each_repository,
)
from tests.process_helpers import checked_git

pytestmark = skip_for_root

_COMMIT_COUNT = ("rev-list", "--count", "--all")
_NEWEST_REFLOG_SUBJECT = ("log", "-g", "-1", "--format=%gs", "HEAD")


@pytest.fixture
def object_modes() -> Iterator[ObjectModes]:
    with restored_object_modes() as modes:
        yield modes


@dataclass(frozen=True)
class CommitCase:
    arguments: tuple[str, ...]
    stdin: str | None = None
    input_is_held: bool = False
    versions_before: tuple[str, ...] = ("one\n", "two\n")
    staged: tuple[str, ...] = ("a.txt",)
    denied_revision: str = "HEAD:a.txt"
    amends: bool = False
    rewritten_after_staging: bool = False
    message_file_content: str | None = None


_CASES = {
    "message flag": CommitCase(("-m", "from flag")),
    "message file": CommitCase(("-F", "message.txt"), message_file_content="from file\n"),
    "stdin held": CommitCase(("-F", "-"), stdin="from stdin\n", input_is_held=True),
    "stdin not held": CommitCase(("-F", "-"), stdin="from stdin\n", input_is_held=False),
    "all tracked": CommitCase(("-a", "-m", "all tracked"), staged=()),
    "amend": CommitCase(("--amend", "-m", "amended"), denied_revision="HEAD~1:a.txt", amends=True),
    "first commit": CommitCase(
        ("-m", "first"), versions_before=(), denied_revision=":a.txt", rewritten_after_staging=True
    ),
    "allow empty": CommitCase(("--allow-empty", "-m", "empty"), staged=(), denied_revision=""),
    "empty message": CommitCase(("--allow-empty-message", "-m", "")),
    "named path beside staged": CommitCase(("-m", "only a", "--", "a.txt"), staged=("b.txt",)),
}


def _prepare_commit(repo: Path, case: CommitCase, object_modes: ObjectModes) -> RetriedGit:
    is_replaced = not case.denied_revision
    if case.message_file_content is not None:
        (repo / "message.txt").write_text(case.message_file_content, encoding="utf-8")
    if not is_replaced:
        (repo / "a.txt").write_text("changed\n", encoding="utf-8")
        (repo / "b.txt").write_text("beside\n", encoding="utf-8")
    for path in case.staged:
        checked_git(repo, "add", "--", path)
    if case.rewritten_after_staging:
        (repo / "a.txt").write_text("not staged, and longer\n", encoding="utf-8")
    if is_replaced:
        return RetriedGit(repo, ["commit", *case.arguments], first_read_is_denied=True, first_run_is_made=True)
    object_modes.remember(loose_object(repo, case.denied_revision)).chmod(0o000)
    return RetriedGit(repo, ["commit", *case.arguments], stdin=case.stdin)


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
@pytest.mark.parametrize("case", _CASES.values(), ids=_CASES.keys())
def test_every_commit_form_succeeds_after_one_run_with_and_without_reflog(
    tmp_path: Path, object_modes: ObjectModes, with_reflog: bool, case: CommitCase
) -> None:
    repo = repository_with_reflog_setting(tmp_path / "repo", case.versions_before, with_reflog=with_reflog)
    old_head, commits_before = head_or_nothing(repo), int(checked_git(repo, *_COMMIT_COUNT))
    parents_of_old = checked_git(repo, "rev-parse", "HEAD^@").split() if old_head else []
    commit = _prepare_commit(repo, case, object_modes)
    result = commit.run(case.input_is_held)
    skip_unless_denied(commit.outcomes[0], "the version of the file that the commit summary reads")
    assert commit.outcomes[0].returncode != 0
    assert head_or_nothing(repo) not in ("", old_head)
    if not with_reflog:
        assert not (repo / ".git" / "logs").exists()
        assert checked_git(repo, *_NEWEST_REFLOG_SUBJECT) == ""
    assert (result.returncode, len(commit.outcomes)) == (0, 1)
    expected_commits = commits_before if case.amends else commits_before + 1
    expected_parents = parents_of_old if case.amends else ([old_head] if old_head else [])
    assert int(checked_git(repo, *_COMMIT_COUNT)) == expected_commits
    assert checked_git(repo, "rev-parse", "HEAD^@").split() == expected_parents


@pytest.mark.parametrize("moves_head", ["git reset -q --soft HEAD~1", "git checkout -q --detach HEAD~1"])
def test_without_reflog_a_hook_reset_or_checkout_to_an_existing_commit_keeps_the_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, moves_head: str
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n", "two\n", "three\n"), with_reflog=False)
    older_commit = checked_git(repo, "rev-parse", "HEAD~1")
    read_by_commit = [
        object_modes.remember(loose_object(repo, revision)) for revision in ("HEAD^{tree}", "HEAD~1^{tree}")
    ]
    denials = [f"chmod 000 '{path}'" for path in read_by_commit]
    install_hook(hooks_directory(repo), "pre-commit", [moves_head, *denials])
    (repo / "b.txt").write_text("beside\n", encoding="utf-8")
    checked_git(repo, "add", "--", "b.txt")
    commit = RetriedGit(repo, ["commit", "-m", "x"])
    result = commit.run()
    skip_unless_denied(commit.outcomes[0], "the root tree the commit reads after its hook")
    assert checked_git(repo, "rev-parse", "HEAD") == older_commit
    assert not (repo / ".git" / "logs").exists()
    assert len(commit.outcomes) == 1
    assert result.returncode == commit.outcomes[0].returncode != 0
    assert "not run again: the first run changed HEAD" in result.stderr.splitlines()[0]


def test_without_reflog_a_hook_reset_to_a_preexisting_child_commit_keeps_the_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=False)
    child = commit_file(repo, "a.txt", "two\n", "existing child")
    checked_git(repo, "reset", "-q", "--hard", "HEAD~1")
    read_by_commit = [
        object_modes.remember(loose_object(repo, revision)) for revision in (f"{child}^{{tree}}", "HEAD^{tree}")
    ]
    denials = [f"chmod 000 '{path}'" for path in read_by_commit]
    install_hook(hooks_directory(repo), "pre-commit", [f"git reset -q --soft {child}", *denials])
    (repo / "b.txt").write_text("caller\n", encoding="utf-8")
    checked_git(repo, "add", "--", "b.txt")
    commit = RetriedGit(repo, ["commit", "-m", "existing child"])
    result = commit.run()
    skip_unless_denied(commit.outcomes[0], "the root tree the commit reads after its hook")
    assert checked_git(repo, "rev-parse", "HEAD") == child
    assert not (repo / ".git" / "logs").exists()
    assert len(commit.outcomes) == 1
    assert result.returncode == commit.outcomes[0].returncode != 0
    assert "not run again: the first run changed HEAD" in result.stderr.splitlines()[0]


@pytest.mark.parametrize("packed", [False, True], ids=["loose", "packed"])
@pytest.mark.parametrize("amends", [False, True], ids=["commit", "amend"])
def test_without_reflog_reset_soft_to_earlier_commit_with_same_content_keeps_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, packed: bool, amends: bool
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=False)
    if amends:
        earlier = commit_file(repo, "a.txt", "same\n", "earlier")
        checked_git(repo, "reset", "-q", "--hard", "HEAD~1")
        commit_file(repo, "a.txt", "other\n", "head")
    else:
        earlier = commit_file(repo, "a.txt", "same\n", "earlier")
        checked_git(repo, "reset", "-q", "--hard", "HEAD~1")
    if packed:
        checked_git(repo, "repack", "-ad", "-q")
    (repo / "a.txt").write_text("same\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    # why: create a fresh loose blob whose mode can be denied even when earlier commits are packed
    (repo / "deny.txt").write_text("deny\n", encoding="utf-8")
    checked_git(repo, "add", "--", "deny.txt")
    deny_path = object_modes.remember(loose_object(repo, ":deny.txt"))
    checked_git(repo, "rm", "-q", "-f", "--cached", "--", "deny.txt")
    install_hook(
        hooks_directory(repo),
        "pre-commit",
        [
            f"git reset -q --soft {earlier}",
            f"chmod 000 '{deny_path}'",
            f"git cat-file -e {deny_path.parent.name}{deny_path.name}",
            f"git cat-file -p {deny_path.parent.name}{deny_path.name} >/dev/null",
        ],
    )
    args = ["commit", "--amend", "-m", "same"] if amends else ["commit", "-m", "same"]
    commit = RetriedGit(repo, args)
    result = commit.run()
    skip_unless_denied(commit.outcomes[0], "the loose object denied inside the hook")
    assert checked_git(repo, "rev-parse", "HEAD") == earlier
    assert not (repo / ".git" / "logs").exists()
    assert len(commit.outcomes) == 1
    assert result.returncode == commit.outcomes[0].returncode != 0
    assert "not run again: the first run changed HEAD" in result.stderr.splitlines()[0]
