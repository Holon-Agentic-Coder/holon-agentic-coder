from __future__ import annotations

import json
import logging
import subprocess

import pytest
from sandbox_executor.flow.pr_changed_files import _pull_request_changed_files, read_head_changed_paths

GATEWAY_TIMEOUT = "HTTP 504: Gateway Timeout"
DIFF_TOO_LARGE = "gh: PullRequest.diff too_large: sorry, this diff is taking too long to generate (HTTP 406)"
SMALL_DIFF = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"
FILES_PAGES = json.dumps([[{"filename": "big/y.py"}]])
FILES_COMMAND = "gh api repos/{owner}/{repo}/pulls/5/files"
PLANS_PATH = "plans/I-1/P-1/P-1_calibration.md"
TWO_FILES_PAGES = json.dumps(
    [
        [{"filename": PLANS_PATH}],
        [{"filename": "src/new_name.py", "previous_filename": "src/old_name.py"}],
    ]
)
FAKE_TOKEN = "ghp_" + "a" * 36


class _ScriptedGh:
    def __init__(self, outcomes: list[tuple[int, str, str]]) -> None:
        self.outcomes = list(outcomes)
        self.argvs: list[list[str]] = []

    def __call__(self, args: list[str], repo_dir: str) -> subprocess.CompletedProcess[str]:
        self.argvs.append(args)
        returncode, stdout, stderr = self.outcomes.pop(0)
        return subprocess.CompletedProcess(["gh", *args], returncode, stdout, stderr)

    def subcommands(self) -> list[str]:
        return [argv[0] for argv in self.argvs]


def _read_changed_files(
    outcomes: list[tuple[int, str, str]],
) -> tuple[tuple[str, ...] | str, _ScriptedGh, list[float]]:
    gh = _ScriptedGh(outcomes)
    sleeps: list[float] = []
    return _pull_request_changed_files(gh, 5, "/repo", sleep_fn=sleeps.append), gh, sleeps


def test_a_diff_read_that_clears_after_a_gateway_timeout_returns_the_changed_paths() -> None:
    changed_files, gh, sleeps = _read_changed_files([(1, "", GATEWAY_TIMEOUT), (0, SMALL_DIFF, "")])

    assert changed_files == ("x.py",)
    assert gh.subcommands() == ["pr", "pr"]
    assert sleeps == [5.0]


def test_a_lasting_gateway_timeout_on_the_diff_read_returns_the_failure_text() -> None:
    changed_files, gh, sleeps = _read_changed_files([(1, "", GATEWAY_TIMEOUT)] * 4)

    assert changed_files == f"'gh pr diff 5' failed: {GATEWAY_TIMEOUT}"
    assert len(gh.argvs) == 4
    assert sleeps == [5.0, 15.0, 30.0]


@pytest.mark.parametrize("stderr", ["HTTP 404: Not Found", "HTTP 422: Unprocessable Entity"])
def test_a_client_error_on_the_diff_read_is_never_retried(stderr: str) -> None:
    changed_files, gh, sleeps = _read_changed_files([(1, "", stderr)])

    assert changed_files == f"'gh pr diff 5' failed: {stderr}"
    assert len(gh.argvs) == 1
    assert sleeps == []


def test_a_files_api_read_that_clears_after_a_gateway_timeout_returns_the_changed_paths() -> None:
    changed_files, gh, sleeps = _read_changed_files(
        [(1, "", DIFF_TOO_LARGE), (1, "", GATEWAY_TIMEOUT), (0, FILES_PAGES, "")]
    )

    assert changed_files == ("big/y.py",)
    assert gh.subcommands() == ["pr", "api", "api"]
    assert sleeps == [5.0]


def test_a_lasting_gateway_timeout_on_the_files_api_returns_the_failure_text() -> None:
    changed_files, gh, sleeps = _read_changed_files([(1, "", DIFF_TOO_LARGE)] + [(1, "", GATEWAY_TIMEOUT)] * 4)

    assert changed_files == f"'{FILES_COMMAND}' failed: {GATEWAY_TIMEOUT}"
    assert gh.subcommands() == ["pr", "api", "api", "api", "api"]
    assert sleeps == [5.0, 15.0, 30.0]


def test_each_retry_is_logged_through_the_module_logger(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.flow.pr_changed_files"):
        _read_changed_files([(1, "", GATEWAY_TIMEOUT), (0, SMALL_DIFF, "")])

    retry_messages = [record.getMessage() for record in caplog.records if record.name.endswith("pr_changed_files")]
    assert len(retry_messages) == 1
    assert "try 1 of 4" in retry_messages[0] and GATEWAY_TIMEOUT in retry_messages[0]


def _read_head_paths(
    outcomes: list[tuple[int, str, str]], pr_number: str = "5"
) -> tuple[tuple[str, ...] | str, _ScriptedGh, list[float]]:
    gh = _ScriptedGh(outcomes)
    sleeps: list[float] = []
    return read_head_changed_paths(gh, pr_number, "/repo", sleep_fn=sleeps.append), gh, sleeps


def test_a_too_large_diff_gives_the_head_reader_every_head_name_and_the_in_flight_reader_its_filtered_names() -> None:
    outcomes = [(1, "", DIFF_TOO_LARGE), (0, TWO_FILES_PAGES, "")]

    head_paths, gh, _ = _read_head_paths(outcomes)
    in_flight_paths, _, _ = _read_changed_files(outcomes)

    assert head_paths == (PLANS_PATH, "src/new_name.py")
    assert gh.argvs[1] == ["api", "--paginate", "--slurp", "repos/{owner}/{repo}/pulls/5/files"]
    assert in_flight_paths == ("src/new_name.py", "src/old_name.py")


def test_the_head_reader_keeps_a_plans_path_from_the_names_only_listing() -> None:
    head_paths, gh, _ = _read_head_paths([(0, f"{PLANS_PATH}\n\n src/x.py \n", "")])

    assert head_paths == (PLANS_PATH, "src/x.py")
    assert gh.argvs == [["pr", "diff", "5", "--name-only"]]


def test_the_head_reader_retries_a_gateway_timeout_through_the_injected_sleep() -> None:
    head_paths, gh, sleeps = _read_head_paths([(1, "", GATEWAY_TIMEOUT), (0, "src/x.py\n", "")])

    assert head_paths == ("src/x.py",)
    assert gh.subcommands() == ["pr", "pr"]
    assert sleeps == [5.0]


def test_the_head_reader_returns_a_redacted_failure_for_a_client_error_without_a_retry() -> None:
    failure, gh, sleeps = _read_head_paths([(1, "", f"HTTP 404: Not Found {FAKE_TOKEN}")])

    assert isinstance(failure, str)
    assert failure.startswith("'gh pr diff 5 --name-only' failed: HTTP 404: Not Found")
    assert FAKE_TOKEN not in failure
    assert len(gh.argvs) == 1
    assert sleeps == []


def test_the_head_reader_returns_the_files_listing_failure_after_a_too_large_diff() -> None:
    failure, gh, _ = _read_head_paths([(1, "", DIFF_TOO_LARGE), (1, "", "HTTP 403: Forbidden")])

    assert failure == f"'{FILES_COMMAND}' failed: HTTP 403: Forbidden"
    assert gh.subcommands() == ["pr", "api"]


@pytest.mark.parametrize("pr_number", ["", "main", "0", "-5", "5/../6", "\u0665"])
def test_the_head_reader_runs_no_command_without_a_positive_pull_request_number(pr_number: str) -> None:
    failure, gh, _ = _read_head_paths([], pr_number)

    assert failure == "the pull request number is not a positive whole number"
    assert gh.argvs == []
