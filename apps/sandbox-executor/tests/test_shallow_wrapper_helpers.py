from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.shallow_wrapper_helpers import (
    ProcessResult,
    assert_log_lines,
    checked_git,
    failed_suite_run,
    write_json_lines,
)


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


def test_a_process_result_defaults_to_a_silent_success_and_takes_code_output_and_error_in_order() -> None:
    silent, failed = ProcessResult(), ProcessResult(128, "partial output", "fatal: bad revision")

    assert (silent.returncode, silent.stdout, silent.stderr) == (0, "", "")
    assert (failed.returncode, failed.stdout, failed.stderr) == (128, "partial output", "fatal: bad revision")


def test_a_log_with_the_expected_texts_and_no_forbidden_text_passes() -> None:
    log = ["review started", "rows pushed"]

    assert_log_lines(log, "started", "rows pushed", absent=["halted"])
    assert_log_lines(log, absent=["halted"])


@pytest.mark.parametrize(
    ("present", "absent", "reason"),
    [
        (("halted",), (), r"missing \['halted'\]"),
        (("started",), ("rows",), r"forbidden \['rows'\]"),
        ((), (), "at least one"),
    ],
    ids=["missing text", "forbidden text", "nothing to check"],
)
def test_a_log_that_breaks_an_expectation_fails(present: tuple[str, ...], absent: tuple[str, ...], reason: str) -> None:
    with pytest.raises(AssertionError, match=reason):
        assert_log_lines(["review started", "rows pushed"], *present, absent=absent)


@pytest.mark.parametrize(
    ("rows", "written"),
    [
        ([{"id": "a", "n": 1}, {"id": "b", "n": None}], b'{"id": "a", "n": 1}\n{"id": "b", "n": null}\n'),
        ([{"title": "Gr\u00f6\u00dfe"}], b'{"title": "Gr\\u00f6\\u00dfe"}\n'),
        ([], b""),
    ],
    ids=["one line per row", "non-ASCII stays escaped", "no rows"],
)
def test_json_lines_are_written_byte_for_byte_and_returned(
    tmp_path: Path, rows: list[dict[str, object]], written: bytes
) -> None:
    ledger = tmp_path / "missing" / "parent" / "ledger.jsonl"

    text = write_json_lines(ledger, rows)

    assert ledger.read_bytes() == written
    assert text == written.decode("ascii")


def test_a_failed_suite_run_carries_the_given_output() -> None:
    result = failed_suite_run("1 failed")

    assert list(result.args) == ["uv", "run", "task", "test"]
    assert (result.returncode, result.stdout, result.stderr) == (1, "1 failed", "")
