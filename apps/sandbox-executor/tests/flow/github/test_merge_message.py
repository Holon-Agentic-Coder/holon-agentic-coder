from __future__ import annotations

import json
import subprocess

import pytest
from sandbox_executor.flow.github.merge_message import (
    MergeMessage,
    compose_merge_message,
    merge_message_refusal,
    merged_message_error,
)

from scripts.check_commit_trailers import ATTRIBUTION_PREFIXES, find_attribution_lines
from scripts.check_commit_trailers import is_attribution_line as script_is_attribution_line

HEAD = "I-1-root/P-2-agent-model--1-add-the-parser/P-3-agent-model/E-4-agent-model/_"
HEAD_SHA = "a" * 40
COMMIT = "0123456789abcdef" * 2 + "01234567"
BODY = f"Merges pull request #7 from {HEAD} at {HEAD_SHA}."
CO_AUTHOR = "Co-authored-by: Agent <agent@example.test>"
COMMIT_PATH = f"repos/{{owner}}/{{repo}}/commits/{COMMIT}"


@pytest.mark.parametrize(
    ("title", "subject"),
    [
        ("feat: add the parser", "feat: add the parser (#7)"),
        ("", f"Merge {HEAD} (#7)"),
        (" \n ", f"Merge {HEAD} (#7)"),
        (None, f"Merge {HEAD} (#7)"),
        (f"feat: add\r\n\n{CO_AUTHOR}\u2028end", f"feat: add {CO_AUTHOR} end (#7)"),
    ],
    ids=["title", "empty", "blank", "missing", "line-breaks"],
)
def test_the_composed_message_is_exact_and_has_no_attribution_finding(title, subject):
    message = compose_merge_message(7, title, HEAD, HEAD_SHA)

    assert message == MergeMessage(subject=subject, body=BODY)
    assert merge_message_refusal(message) is None
    assert find_attribution_lines(f"{message.subject}\n\n{message.body}") == []


ATTRIBUTION_CANDIDATES = [
    *(f"{prefix}: someone" for prefix in ATTRIBUTION_PREFIXES),
    *(f"  {prefix.upper()}: someone" for prefix in ATTRIBUTION_PREFIXES),
    "\N{ROBOT FACE} Generated with [Claude Code](https://example.test)",
    "\t\N{ROBOT FACE}Co-Authored-By: someone",
    "Generated with care",
    "co authored by: someone",
    "Adds co-authored-by handling",
    "Reviewed-by: someone",
    "# Co-authored-by: someone",
    "\N{ROBOT FACE} robots",
]


@pytest.mark.parametrize("line", ATTRIBUTION_CANDIDATES)
def test_the_refusal_agrees_with_the_commit_trailer_script(line):
    expected = script_is_attribution_line(line)

    assert (merge_message_refusal(MergeMessage(subject=line, body=BODY)) is not None) is expected
    assert (merge_message_refusal(MergeMessage(subject="feat: x", body=f"{BODY}\n\n{line}")) is not None) is expected
    assert bool(find_attribution_lines(line)) is expected


@pytest.mark.parametrize(
    ("message", "fragment"),
    [
        (compose_merge_message(7, CO_AUTHOR, HEAD, HEAD_SHA), f"the subject carries the attribution line '{CO_AUTHOR}"),
        (MergeMessage("feat: x", f"{BODY}\n{CO_AUTHOR}"), f"the body carries the attribution line '{CO_AUTHOR}'"),
        (MergeMessage(" ", BODY), "a blank subject"),
        (MergeMessage("feat: x", "\n"), "a blank body"),
    ],
    ids=["attributed-title", "attributed-body", "blank-subject", "blank-body"],
)
def test_an_attributed_or_blank_message_is_refused(message, fragment):
    assert fragment in (merge_message_refusal(message) or "")


class CommitApi:
    def __init__(self, stdout: str | None, code: int = 0, stderr: str | None = ""):
        self.stdout, self.code, self.stderr = stdout, code, stderr
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(args), cwd))
        return subprocess.CompletedProcess(["gh", *args], self.code, self.stdout, self.stderr)


def test_a_clean_merged_message_is_read_once_and_accepted():
    api = CommitApi(json.dumps({"sha": COMMIT, "commit": {"message": f"feat: x (#7)\n\n{BODY}"}}))

    assert merged_message_error("/repo", 7, COMMIT, api) is None
    assert api.calls == [(["api", COMMIT_PATH], "/repo")]


def test_an_attributed_merged_message_names_the_pr_the_commit_and_the_line():
    error = merged_message_error(
        "/repo",
        7,
        COMMIT,
        CommitApi(json.dumps({"sha": COMMIT, "commit": {"message": f"feat: x (#7)\n\n{BODY}\n\n{CO_AUTHOR}"}})),
    )

    assert error == f"PR #7 is merged as {COMMIT}, but its message carries the attribution line '{CO_AUTHOR}'"


@pytest.mark.parametrize(
    ("api", "cause"),
    [
        (CommitApi("", 1, "HTTP 502"), "HTTP 502"),
        (CommitApi(json.dumps({"sha": COMMIT, "commit": {"message": "feat: x"}}), 1, "HTTP 502"), "HTTP 502"),
        (CommitApi("", 127, None), "exit code 127"),
        (CommitApi("not json"), "no commit message"),
        (CommitApi(None), "no commit message"),
        (CommitApi("[]"), "no commit message"),
        (CommitApi('{"commit": []}'), "no commit message"),
        (CommitApi('{"commit": {}}'), "no commit message"),
        (CommitApi(json.dumps({"sha": COMMIT, "commit": {"message": 5}})), "no commit message"),
        (CommitApi(json.dumps({"sha": COMMIT, "commit": {"message": " \n"}})), "no commit message"),
    ],
    ids=[
        "http-error",
        "error-with-output",
        "no-stderr",
        "invalid-json",
        "no-stdout",
        "list",
        "commit-not-an-object",
        "missing-message",
        "message-not-text",
        "blank-message",
    ],
)
def test_an_unreadable_merged_message_fails_closed(api, cause):
    error = merged_message_error("/repo", 7, COMMIT, api) or ""

    assert error.startswith(f"PR #7 is merged as {COMMIT}, but its commit message could not be read: ")
    assert cause in error


@pytest.mark.parametrize(
    ("commit", "cause"),
    [
        (None, "gh reported no merge commit id"),
        ("", "gh reported no merge commit id"),
        ("abc123", "'abc123' is not a commit id"),
        (f"{COMMIT}\n", "is not a commit id"),
        (COMMIT.upper(), "is not a commit id"),
        ("../../pulls/7", "is not a commit id"),
        ("a" * 65, "is not a commit id"),
    ],
    ids=["none", "empty", "short", "newline", "upper-case", "path", "too-long"],
)
def test_a_missing_or_invalid_commit_id_fails_closed_without_calling_gh(commit, cause):
    api = CommitApi(json.dumps({"sha": COMMIT, "commit": {"message": "feat: x"}}))

    error = merged_message_error("/repo", 7, commit, api) or ""

    assert "PR #7" in error and "could not be read" in error and cause in error
    assert api.calls == []


def test_secrets_are_redacted_from_a_read_error():
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"

    error = merged_message_error("/repo", 7, COMMIT, CommitApi("", 1, f"bad credentials for {token}")) or ""

    assert "bad credentials" in error and token not in error
