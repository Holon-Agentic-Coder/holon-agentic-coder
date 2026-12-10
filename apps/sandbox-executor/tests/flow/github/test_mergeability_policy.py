"""Literal-only tests for the I/O-free mergeability and merge refusal verdicts in ``mergeability_policy.py``."""

from __future__ import annotations

import subprocess

import pytest
from sandbox_executor.flow.github.mergeability_policy import (
    gh_view_verdict,
    merge_refusal_reason,
    merge_tree_verdict,
    mergeability_result,
    missing_ref_result,
)
from sandbox_executor.flow.github.pr import check_pr_mergeability

from tests.flow.github.fake_github import FakeGitHub
from tests.flow.sleep_patch import scoped_sleep_patch

PLAN = "I-1-root/P-2-agent-model/_"


def local(mergeable: str, status: str, *, is_dirty: bool = False, diagnostics: dict | None = None) -> dict:
    return {
        "mergeable": mergeable,
        "merge_state_status": status,
        "is_dirty": is_dirty,
        "source": "git_local",
        "pr_number": None,
        "pr_state": "",
        "status_check_rollup": None,
        "diagnostics": diagnostics or {},
    }


@pytest.mark.parametrize(
    ("data", "mergeable", "status", "is_dirty", "still_computing"),
    [
        ({"mergeable": "MERGEABLE", "mergeStateStatus": "DIRTY"}, "MERGEABLE", "DIRTY", True, False),
        ({"mergeable": "CONFLICTING", "mergeStateStatus": "BLOCKED"}, "CONFLICTING", "BLOCKED", True, False),
        ({"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}, "MERGEABLE", "CLEAN", False, False),
        ({"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}, "UNKNOWN", "UNKNOWN", False, True),
        ({}, "UNKNOWN", "UNKNOWN", False, True),
        ({"mergeable": "conflicting", "mergeStateStatus": "dirty"}, "CONFLICTING", "DIRTY", True, False),
    ],
)
def test_gh_view_verdict(data, mergeable, status, is_dirty, still_computing):
    result, computing = gh_view_verdict(data)
    assert computing is still_computing
    assert result == {
        "mergeable": mergeable,
        "merge_state_status": status,
        "is_dirty": is_dirty,
        "source": "github_cli",
        "pr_number": None,
        "pr_state": "",
        "status_check_rollup": None,
        "diagnostics": {},
    }


def test_gh_view_verdict_carries_the_pr_number_and_rollup():
    data = {"number": 7, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "statusCheckRollup": [{"x": 1}]}
    result, _ = gh_view_verdict(data)
    assert (result["pr_number"], result["status_check_rollup"]) == (7, [{"x": 1}])


MERGED_PR_598_VIEW = {"number": 598, "state": "merged", "mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"}


def test_gh_view_verdict_reports_a_merged_pr_as_settled_with_its_unknown_mergeability():
    result, computing = gh_view_verdict(MERGED_PR_598_VIEW)
    assert computing is False
    assert (result["pr_state"], result["mergeable"], result["merge_state_status"]) == ("MERGED", "UNKNOWN", "UNKNOWN")
    assert result["pr_number"] == 598


def test_gh_view_verdict_keeps_an_open_pr_with_unknown_mergeability_computing():
    result, computing = gh_view_verdict({**MERGED_PR_598_VIEW, "state": "OPEN"})
    assert computing is True
    assert result["pr_state"] == "OPEN"


def _failing_git(stderr):
    def run_git(args, cwd, check):
        return subprocess.CompletedProcess(args, 128, stdout="", stderr=stderr)

    return run_git


def _raising_git(args, cwd, check):
    raise ValueError("boom")


def _local_mergeability_with_git(monkeypatch, repo_dir, run_git):
    monkeypatch.setattr("sandbox_executor.flow.github.pr.run_git", run_git)
    return check_pr_mergeability(repo_dir, "feature", github=FakeGitHub(available=False))


def test_every_local_verdict_carries_an_empty_pr_state(monkeypatch):
    local_results = [
        merge_tree_verdict(0, ""),
        missing_ref_result("origin/feature", "branch", [], ""),
        _local_mergeability_with_git(monkeypatch, "/repo", _failing_git("")),
        _local_mergeability_with_git(monkeypatch, "/repo", _raising_git),
        mergeability_result("MERGEABLE", "CLEAN"),
    ]
    assert [result["pr_state"] for result in local_results] == [""] * len(local_results)


def test_check_pr_mergeability_returns_a_merged_view_without_retrying():
    github = FakeGitHub(views=[MERGED_PR_598_VIEW, MERGED_PR_598_VIEW])
    with scoped_sleep_patch("sandbox_executor.flow.github.pr") as sleep:
        result = check_pr_mergeability("/fake/repo", "feature", github=github)
    assert result["pr_state"] == "MERGED"
    assert result["source"] == "github_cli"
    assert github.methods() == ["mergeability"]
    sleep.assert_not_called()


def test_merge_tree_verdict_maps_exit_codes():
    assert merge_tree_verdict(0, "") == local("MERGEABLE", "CLEAN")
    assert merge_tree_verdict(1, "conflict") == local("CONFLICTING", "DIRTY", is_dirty=True)
    assert merge_tree_verdict(128, " fatal: refusing \n") == local(
        "UNKNOWN", "UNKNOWN", diagnostics={"merge_tree_exit_code": 128, "stderr": "fatal: refusing"}
    )
    assert merge_tree_verdict(2, None) == local(
        "UNKNOWN", "UNKNOWN", diagnostics={"merge_tree_exit_code": 2, "stderr": ""}
    )


def test_missing_ref_result():
    assert missing_ref_result("origin/feature", "branch", ["feature", "origin/feature"], "bad ref") == local(
        "UNKNOWN",
        "MISSING_REF",
        diagnostics={
            "missing_ref": "origin/feature",
            "ref_role": "branch",
            "candidates_tried": ["feature", "origin/feature"],
            "stderr": "bad ref",
            "message": "cannot evaluate mergeability for ref origin/feature",
        },
    )


def test_not_a_repository_and_local_error_results(monkeypatch):
    assert _local_mergeability_with_git(monkeypatch, "/tmp/x", _failing_git("fatal")) == local(
        "UNKNOWN", "UNKNOWN", diagnostics={"error": "not a git repository: /tmp/x", "stderr": "fatal"}
    )
    assert _local_mergeability_with_git(monkeypatch, "/tmp/x", _raising_git) == local(
        "UNKNOWN", "UNKNOWN", diagnostics={"error": "boom"}
    )


def test_mergeability_result_gives_each_result_its_own_diagnostics():
    first, second = mergeability_result("UNKNOWN", "UNKNOWN"), mergeability_result("UNKNOWN", "UNKNOWN")
    first["diagnostics"]["error"] = "x"
    assert second["diagnostics"] == {}


@pytest.mark.parametrize(
    ("base", "expected", "default", "reason"),
    [
        (
            PLAN,
            PLAN,
            None,
            "the repository default branch could not be determined, so the merge is refused (fail closed)",
        ),
        (
            PLAN,
            PLAN,
            "  ",
            "the repository default branch could not be determined, so the merge is refused (fail closed)",
        ),
        ("", PLAN, "main", "the PR base or the expected plan branch is empty"),
        (PLAN, None, "main", "the PR base or the expected plan branch is empty"),
        ("main", "main", "main", "the expected base 'main' is main, master or the repository default branch 'main'"),
        ("master", PLAN, "main", "the PR base 'master' is main, master or the repository default branch 'main'"),
        ("trunk", PLAN, "origin/trunk", "the PR base 'trunk' is main, master or the repository default branch 'trunk'"),
        ("refs/heads/feature", PLAN, "main", f"the PR base 'feature' is not the expected plan branch '{PLAN}'"),
        (f"origin/{PLAN}", f"refs/heads/{PLAN}", "main", None),
        (PLAN, PLAN, "main", None),
    ],
)
def test_merge_refusal_reason(base, expected, default, reason):
    assert merge_refusal_reason(base, expected, default) == reason
