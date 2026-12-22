from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from sandbox_executor.orchestration.superseded_pr_gh import (
    HeadedPullRequest,
    ReplacementSnapshot,
    pull_request_actions,
    read_open_pull_requests,
    read_replacement,
    worktree_runner,
)
from sandbox_executor.orchestration.superseded_pr_settlement import (
    REPLACEMENT_CLOSED_UNMERGED,
    REPLACEMENT_MERGED,
    REPLACEMENT_OPEN,
    closed_by_marker,
)

LIST_ARGV = [
    "pr",
    "list",
    "--state",
    "open",
    "--limit",
    "200",
    "--json",
    "number,headRefName,body,comments,files,isDraft,isCrossRepository",
]


class ScriptedRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.responses: dict[tuple[str, ...], tuple[int, str, str]] = {}

    def respond(self, prefix: Sequence[str], stdout: object = "", returncode: int = 0, stderr: str = "") -> None:
        text = stdout if isinstance(stdout, str) else json.dumps(stdout)
        self.responses[tuple(prefix)] = (returncode, text, stderr)

    def respond_worktrees(self, *worktrees: tuple[str, str]) -> None:
        entries = [f"worktree {path}\nHEAD abc123\nbranch refs/heads/{branch}\n\n" for path, branch in worktrees]
        self.respond(["worktree", "list"], "".join(entries))

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        argv = list(args)
        self.calls.append(argv)
        matching = [prefix for prefix in self.responses if tuple(argv[: len(prefix)]) == prefix]
        returncode, stdout, stderr = self.responses[max(matching, key=len)] if matching else (0, "", "")
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    def calls_starting_with(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls if tuple(call[: len(prefix)]) == prefix]


def test_open_pull_requests_map_to_headed_pull_requests() -> None:
    gh = ScriptedRunner()
    gh.respond(
        ["pr", "list"],
        [
            {
                "number": 5,
                "headRefName": "feature/five",
                "body": "Closes #12\nRefs #34",
                "comments": [{"body": "first"}, {"body": "second"}],
                "files": [{"path": "a.py"}, {"path": "b/c.py"}],
                "isDraft": True,
            },
            {
                "number": 6,
                "headRefName": "six",
                "body": "Refs #34 then Closes #12",
                "comments": [],
                "files": [],
                "isCrossRepository": True,
            },
            {"number": 7, "headRefName": "seven", "body": None, "comments": [], "files": [], "isDraft": False},
        ],
    )
    pull_requests = read_open_pull_requests(gh)
    assert gh.calls == [LIST_ARGV]
    assert pull_requests == (
        HeadedPullRequest(
            number=5,
            card_id="12",
            body="Closes #12\nRefs #34",
            comments=("first", "second"),
            files=("a.py", "b/c.py"),
            is_draft=True,
            head_ref_name="feature/five",
        ),
        HeadedPullRequest(
            number=6,
            card_id="34",
            body="Refs #34 then Closes #12",
            head_ref_name="six",
            is_cross_repository=True,
        ),
        HeadedPullRequest(number=7, card_id="pr-7", head_ref_name="seven"),
    )


def test_open_pull_requests_are_none_when_gh_fails() -> None:
    gh = ScriptedRunner()
    gh.respond(["pr", "list"], returncode=1, stderr="boom")
    assert read_open_pull_requests(gh) is None


def test_open_pull_requests_are_none_on_invalid_json() -> None:
    gh = ScriptedRunner()
    gh.respond(["pr", "list"], "not json")
    assert read_open_pull_requests(gh) is None


@pytest.mark.parametrize(
    ("gh_state", "state"),
    [("MERGED", REPLACEMENT_MERGED), ("CLOSED", REPLACEMENT_CLOSED_UNMERGED), ("OPEN", REPLACEMENT_OPEN)],
)
def test_replacement_states_map_to_settlement_states(gh_state: str, state: str) -> None:
    gh = ScriptedRunner()
    gh.respond(["pr", "view", "9"], {"state": gh_state, "url": "https://x/pull/9", "mergeCommit": {"oid": "f00"}})
    assert read_replacement(gh, 9) == ReplacementSnapshot(state=state, url="https://x/pull/9", merge_commit="f00")
    assert gh.calls == [["pr", "view", "9", "--json", "state,url,mergeCommit,comments"]]


def test_a_replacement_closed_against_a_later_one_names_it() -> None:
    gh = ScriptedRunner()
    comments = [{"body": "unrelated"}, {"body": f"{closed_by_marker(4)}\nClosed because superseded"}]
    gh.respond(["pr", "view"], {"state": "CLOSED", "url": "u", "mergeCommit": None, "comments": comments})
    snapshot = read_replacement(gh, 3)
    assert snapshot is not None
    assert snapshot.closed_by == 4


def test_a_replacement_without_merge_commit_has_an_empty_one() -> None:
    gh = ScriptedRunner()
    gh.respond(["pr", "view"], {"state": "CLOSED", "url": "u", "mergeCommit": None})
    assert read_replacement(gh, 9) == ReplacementSnapshot(state=REPLACEMENT_CLOSED_UNMERGED, url="u", merge_commit="")


@pytest.mark.parametrize(
    ("stdout", "returncode"),
    [("", 1), ("not json", 0), ("[]", 0), (json.dumps({"state": "DRAFT", "url": "u"}), 0)],
)
def test_replacement_is_none_on_failure_or_unknown_state(stdout: str, returncode: int) -> None:
    gh = ScriptedRunner()
    gh.respond(["pr", "view"], stdout, returncode=returncode)
    assert read_replacement(gh, 9) is None


def test_comment_and_close_run_exact_commands_without_deleting_the_branch() -> None:
    gh = ScriptedRunner()
    actions = pull_request_actions(gh, ScriptedRunner(), {})
    actions.comment_on(4, "closing text")
    actions.close(4)
    assert gh.calls == [["pr", "comment", "4", "--body", "closing text"], ["pr", "close", "4"]]
    assert not any("--delete-branch" in call for call in gh.calls)


def test_a_failing_close_raises_with_the_stderr() -> None:
    gh = ScriptedRunner()
    gh.respond(["pr", "close"], returncode=1, stderr="not allowed\n")
    actions = pull_request_actions(gh, ScriptedRunner(), {})
    with pytest.raises(RuntimeError, match="not allowed"):
        actions.close(4)


def test_prune_deletes_the_branch_and_removes_only_its_worktree() -> None:
    git = ScriptedRunner()
    git.respond_worktrees(("/repo", "feature/four"), ("/wt/four", "feature/four"), ("/wt/other", "feature/four-b"))
    pull_request_actions(ScriptedRunner(), git, {4: "feature/four"}).prune(4)
    assert git.calls == [
        ["push", "origin", "--delete", "feature/four"],
        ["worktree", "list", "--porcelain"],
        ["worktree", "remove", "/wt/four"],
    ]
    assert not any("--force" in call for call in git.calls)


def test_prune_handles_a_porcelain_listing_without_a_trailing_blank_line() -> None:
    git = ScriptedRunner()
    listing = (
        "worktree /repo\nHEAD abc123\nbranch refs/heads/main\n\nworktree /wt/four\nHEAD abc123\nbranch refs/heads/four"
    )
    git.respond(["worktree", "list"], listing)
    pull_request_actions(ScriptedRunner(), git, {4: "four"}).prune(4)
    assert git.calls_starting_with("worktree", "remove") == [["worktree", "remove", "/wt/four"]]


@pytest.mark.parametrize("branches", [{}, {4: "-x"}, {4: ""}])
def test_prune_raises_without_a_safe_recorded_branch(branches: dict[int, str]) -> None:
    git = ScriptedRunner()
    with pytest.raises(RuntimeError):
        pull_request_actions(ScriptedRunner(), git, branches).prune(4)
    assert git.calls == []


def test_a_failing_branch_delete_raises_and_removes_no_worktree() -> None:
    git = ScriptedRunner()
    git.respond(["push"], returncode=1, stderr="remote ref does not exist")
    with pytest.raises(RuntimeError, match="remote ref does not exist"):
        pull_request_actions(ScriptedRunner(), git, {4: "four"}).prune(4)
    assert git.calls == [["push", "origin", "--delete", "four"]]


def test_the_git_worktree_runner_runs_in_the_given_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    completed = worktree_runner("git", repo)(["worktree", "list", "--porcelain"])
    assert completed.returncode == 0
    assert f"worktree {repo.resolve()}" in completed.stdout
