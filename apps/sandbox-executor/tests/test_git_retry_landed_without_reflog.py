from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.git_retry_repos import (
    ObjectModes,
    RetriedGit,
    commit_file,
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


@pytest.fixture
def object_modes() -> Iterator[ObjectModes]:
    with restored_object_modes() as modes:
        yield modes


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
