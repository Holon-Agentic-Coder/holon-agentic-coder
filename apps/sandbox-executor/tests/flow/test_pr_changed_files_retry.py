from __future__ import annotations

import json
import logging
import subprocess
from typing import Any

import pytest
from sandbox_executor.flow.pr_changed_files import (
    PullRequestPatch,
    _pull_request_changed_files,
    read_head_changed_paths,
    read_pull_request_patch,
)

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


PATCHED_FILE = {
    "filename": "src/patched.py",
    "status": "modified",
    "changes": 1,
    "patch": "@@ -0,0 +1 @@\n+patched_fn()",
}


def _read_patch(
    outcomes: list[tuple[int, str, str]], pr_number: str = "5"
) -> tuple[PullRequestPatch, _ScriptedGh, list[float]]:
    gh = _ScriptedGh(outcomes)
    sleeps: list[float] = []
    return read_pull_request_patch(gh, pr_number, "/repo", sleep_fn=sleeps.append), gh, sleeps


def _read_patch_from_listing(pages: list[list[dict[str, Any]]]) -> PullRequestPatch:
    patch, _, _ = _read_patch([(1, "", DIFF_TOO_LARGE), (0, json.dumps(pages), "")])
    return patch


@pytest.mark.parametrize("diff_text", [SMALL_DIFF, ""])
def test_the_patch_reader_returns_a_full_diff_unchanged_with_one_command(diff_text: str) -> None:
    patch, gh, _ = _read_patch([(0, diff_text, "")])

    assert patch == PullRequestPatch(diff_text, None)
    assert gh.argvs == [["pr", "diff", "5"]]


def test_the_patch_reader_joins_names_and_patches_of_every_page_after_a_too_large_diff() -> None:
    renamed_file = {
        "filename": "src/new_name.py",
        "previous_filename": "src/old_name.py",
        "status": "renamed",
        "changes": 1,
        "patch": "@@ -1 +1 @@\n+renamed_fn()",
    }

    patch = _read_patch_from_listing([[PATCHED_FILE], [renamed_file]])

    assert patch.unread_reason is None
    assert patch.text.splitlines() == [
        "src/patched.py",
        "@@ -0,0 +1 @@",
        "+patched_fn()",
        "src/new_name.py",
        "src/old_name.py",
        "@@ -1 +1 @@",
        "+renamed_fn()",
    ]


def test_the_patch_reader_retries_a_gateway_timeout_on_the_diff_read() -> None:
    patch, gh, sleeps = _read_patch([(1, "", GATEWAY_TIMEOUT), (0, SMALL_DIFF, "")])

    assert patch == PullRequestPatch(SMALL_DIFF)
    assert gh.subcommands() == ["pr", "pr"]
    assert sleeps == [5.0]


def test_the_patch_reader_retries_a_gateway_timeout_on_the_files_listing() -> None:
    patch, gh, sleeps = _read_patch(
        [(1, "", DIFF_TOO_LARGE), (1, "", GATEWAY_TIMEOUT), (0, json.dumps([[PATCHED_FILE]]), "")]
    )

    assert "+patched_fn()" in patch.text
    assert patch.unread_reason is None
    assert gh.subcommands() == ["pr", "api", "api"]
    assert sleeps == [5.0]


@pytest.mark.parametrize(
    ("outcomes", "expected_start"),
    [
        ([(1, "", f"HTTP 404: Not Found {FAKE_TOKEN}")], "'gh pr diff 5' failed: HTTP 404: Not Found"),
        (
            [(1, "", DIFF_TOO_LARGE), (1, "", f"HTTP 403: Forbidden {FAKE_TOKEN}")],
            f"'{FILES_COMMAND}' failed: HTTP 403: Forbidden",
        ),
    ],
)
def test_the_patch_reader_gives_a_redacted_reason_for_a_lasting_failure(
    outcomes: list[tuple[int, str, str]], expected_start: str
) -> None:
    patch, gh, sleeps = _read_patch(outcomes)

    assert patch.text == ""
    assert patch.unread_reason is not None and patch.unread_reason.startswith(expected_start)
    assert FAKE_TOKEN not in patch.unread_reason
    assert len(gh.argvs) == len(outcomes)
    assert sleeps == []


def test_the_patch_reader_reports_a_files_listing_that_is_not_json() -> None:
    patch, _, _ = _read_patch([(1, "", DIFF_TOO_LARGE), (0, "<html>", "")])

    assert patch == PullRequestPatch("", f"'{FILES_COMMAND}' returned output that is not JSON")


@pytest.mark.parametrize(
    "file_without_patch",
    [
        {"filename": "assets/logo.png", "status": "modified", "changes": 0},
        {"filename": "src/empty/__init__.py", "status": "added", "changes": 0},
        {"filename": "src/moved.py", "previous_filename": "src/was.py", "status": "renamed", "changes": 9},
        {"filename": "src/blank_patch.py", "status": "modified", "changes": 2, "patch": " \n"},
        {"filename": "src/malformed_patch.py", "status": "modified", "changes": 2, "patch": 7},
    ],
)
def test_the_patch_reader_names_a_file_without_a_patch_and_keeps_the_text_it_read(
    file_without_patch: dict[str, Any],
) -> None:
    patch = _read_patch_from_listing([[file_without_patch], [PATCHED_FILE]])

    assert patch.unread_reason == (
        f"'{FILES_COMMAND}' returned no patch for 1 file(s), first: {file_without_patch['filename']}"
    )
    assert file_without_patch["filename"] in patch.text
    assert "+patched_fn()" in patch.text


def test_a_rename_without_changes_does_not_make_the_patch_incomplete() -> None:
    pure_rename = {"filename": "src/new.py", "previous_filename": "src/old.py", "status": "renamed", "changes": 0}

    patch = _read_patch_from_listing([[pure_rename, PATCHED_FILE]])

    assert patch.unread_reason is None
    assert "src/old.py" in patch.text


def test_a_secret_in_the_name_of_a_file_without_a_patch_is_redacted() -> None:
    patch = _read_patch_from_listing([[{"filename": f"assets/{FAKE_TOKEN}.png", "status": "added"}]])

    assert patch.unread_reason is not None and "returned no patch for 1 file(s)" in patch.unread_reason
    assert FAKE_TOKEN not in patch.unread_reason


@pytest.mark.parametrize(
    ("file_count", "expected_reason"),
    [(2999, None), (3000, "the files listing reached GitHub's limit of 3000 files")],
)
def test_a_files_listing_at_the_github_limit_is_incomplete(file_count: int, expected_reason: str | None) -> None:
    patch = _read_patch_from_listing([[PATCHED_FILE] * file_count])

    assert patch.unread_reason == expected_reason


def test_a_long_file_name_does_not_cut_off_the_listing_limit() -> None:
    long_name_without_patch = {"filename": "d/" * 400 + "logo.png", "status": "added"}

    patch = _read_patch_from_listing([[long_name_without_patch, *[PATCHED_FILE] * 2999]])

    assert patch.unread_reason is not None and len(patch.unread_reason) == 300
    assert "limit of 3000 files" in patch.unread_reason and "returned no patch" in patch.unread_reason


@pytest.mark.parametrize("pr_number", ["", "main", "0", "-5", "5/../6", "\u0665"])
def test_the_patch_reader_runs_no_command_without_a_positive_pull_request_number(pr_number: str) -> None:
    patch, gh, _ = _read_patch([], pr_number)

    assert patch == PullRequestPatch("", "the pull request number is not a positive whole number")
    assert gh.argvs == []
