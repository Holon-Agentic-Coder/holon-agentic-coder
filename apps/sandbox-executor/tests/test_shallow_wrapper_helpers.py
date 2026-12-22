from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.shallow_wrapper_helpers import checked_git


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    checked_git(tmp_path, "init", "-q")
    (tmp_path / "tracked.txt").write_text("first\n", encoding="utf-8")
    checked_git(tmp_path, "add", "tracked.txt")
    checked_git(
        tmp_path, "-c", "user.name=Setup", "-c", "user.email=setup@example.com", "commit", "-q", "-m", "add tracked"
    )
    return tmp_path


def test_output_is_stripped_unless_the_caller_asks_for_it_raw(repo: Path) -> None:
    (repo / "tracked.txt").write_text("second\n", encoding="utf-8")

    assert checked_git(repo, "status", "--porcelain") == "M tracked.txt"
    assert checked_git(repo, "status", "--porcelain", strip=False) == " M tracked.txt\n"


def test_stdin_reaches_git(repo: Path) -> None:
    assert checked_git(repo, "hash-object", "--stdin", stdin="first\n") == checked_git(
        repo, "rev-parse", "HEAD:tracked.txt"
    )


def test_passed_environment_reaches_git(repo: Path) -> None:
    identity = {
        "GIT_AUTHOR_NAME": "Env Author",
        "GIT_AUTHOR_EMAIL": "author@example.com",
        "GIT_COMMITTER_NAME": "Env Committer",
        "GIT_COMMITTER_EMAIL": "committer@example.com",
    }

    checked_git(repo, "commit", "-q", "--allow-empty", "-m", "from env", env={**os.environ, **identity})

    assert checked_git(repo, "log", "-1", "--format=%an <%ae>") == "Env Author <author@example.com>"


def test_failing_command_raises_with_the_stderr_of_git_as_a_note(repo: Path) -> None:
    with pytest.raises(subprocess.CalledProcessError) as raised:
        checked_git(repo, "rev-parse", "--verify", "no-such-ref")

    assert raised.value.returncode != 0
    assert "fatal: Needed a single revision" in "".join(raised.value.__notes__)
