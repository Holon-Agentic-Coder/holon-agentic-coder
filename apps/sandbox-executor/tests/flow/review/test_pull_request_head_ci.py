from __future__ import annotations

import os
from pathlib import Path

import pytest
from sandbox_executor.flow.review.head_test_evidence import (
    TEST_SOURCE_CI_HEAD,
    HeadEvidenceDecisionInput,
    choose_evidence,
)
from sandbox_executor.flow.review.pull_request_head_ci import _PrHeadCiLookup
from sandbox_executor.git import run_git

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(repo: Path, *args: str) -> str:
    return run_git(list(args), cwd=str(repo), env=_GIT_ENV).stdout.strip()


def _init_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _write_and_commit(repo, {"src/app.py": "x = 1\n"}, "initial commit")
    return repo, _git(repo, "rev-parse", "HEAD")


def _write_and_commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "--", *files.keys())
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _green_ci() -> dict[str, object]:
    return {"source": "github_cli", "all_passed": True, "pending": 0, "failed": 0}


def _choose(local_head: str, pr_head: str | None) -> str:
    return choose_evidence(
        HeadEvidenceDecisionInput(
            ci_status=_green_ci(),
            stage_3_evidence=(None, False),
            stage_3_head="",
            current_head=local_head,
            pr_head_sha=pr_head,
        )
    )


def test_equal_head_short_circuits_and_caches(tmp_path: Path) -> None:
    calls: list[str] = []

    def reader(target: str) -> str:
        calls.append(target)
        return "a" * 40

    lookup = _PrHeadCiLookup(reader, str(tmp_path), target="branch-a")
    head = "a" * 40
    assert lookup(head) == head
    assert lookup(head) == head
    assert calls == ["branch-a"]
    assert _choose(head, lookup(head)) == TEST_SOURCE_CI_HEAD


def test_one_ledger_commit_ahead_accepts_and_caches(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    local_head = _write_and_commit(repo, {"holon-knowledge/ledger/reviews.jsonl": '{"id": 1}\n'}, "ledger 1")
    calls: list[str] = []

    def reader(target: str) -> str:
        calls.append(target)
        return pr_head

    lookup = _PrHeadCiLookup(reader, str(repo), target="exec-branch")
    matched = lookup(local_head)
    assert matched == local_head
    assert lookup(local_head) == local_head
    assert calls == ["exec-branch"]
    assert _choose(local_head, matched) == TEST_SOURCE_CI_HEAD


def test_two_ledger_commits_ahead_accepts(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    _write_and_commit(repo, {"holon-knowledge/ledger/reviews.jsonl": '{"id": 1}\n'}, "ledger 1")
    local_head = _write_and_commit(repo, {"holon-knowledge/ledger/executions.jsonl": '{"id": 2}\n'}, "ledger 2")
    lookup = _PrHeadCiLookup(lambda _t: pr_head, str(repo), target="exec-branch")
    matched = lookup(local_head)
    assert matched == local_head
    assert _choose(local_head, matched) == TEST_SOURCE_CI_HEAD


def test_non_ledger_file_alone_is_rejected_and_not_cached(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    local_head = _write_and_commit(repo, {"src/app.py": "x = 2\n"}, "code change")
    calls: list[str] = []

    def reader(target: str) -> str:
        calls.append(target)
        return pr_head

    lookup = _PrHeadCiLookup(reader, str(repo), target="exec-branch")
    assert lookup(local_head) == pr_head
    assert lookup(local_head) == pr_head
    assert len(calls) == 2
    assert _choose(local_head, lookup(local_head)) != TEST_SOURCE_CI_HEAD


def test_non_ledger_and_ledger_in_same_commit_is_rejected(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    local_head = _write_and_commit(
        repo,
        {"src/app.py": "x = 2\n", "holon-knowledge/ledger/reviews.jsonl": '{"id": 1}\n'},
        "mixed commit",
    )
    lookup = _PrHeadCiLookup(lambda _t: pr_head, str(repo), target="exec-branch")
    result = lookup(local_head)
    assert result == pr_head
    assert _choose(local_head, result) != TEST_SOURCE_CI_HEAD


def test_non_ledger_commit_followed_by_revert_is_rejected(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    bad = _write_and_commit(repo, {"src/app.py": "x = 2\n"}, "temp code change")
    _git(repo, "revert", "--no-edit", bad)
    local_head = _git(repo, "rev-parse", "HEAD")
    assert _git(repo, "diff", pr_head, local_head) == ""
    lookup = _PrHeadCiLookup(lambda _t: pr_head, str(repo), target="exec-branch")
    result = lookup(local_head)
    assert result == pr_head
    assert _choose(local_head, result) != TEST_SOURCE_CI_HEAD


def test_merge_commit_touching_only_ledger_is_rejected(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "side")
    _write_and_commit(repo, {"holon-knowledge/ledger/side.jsonl": '{"side": 1}\n'}, "side ledger")
    _git(repo, "checkout", "main")
    _write_and_commit(repo, {"holon-knowledge/ledger/main.jsonl": '{"main": 1}\n'}, "main ledger")
    _git(repo, "merge", "--no-ff", "side", "-m", "merge ledger side")
    local_head = _git(repo, "rev-parse", "HEAD")
    lookup = _PrHeadCiLookup(lambda _t: pr_head, str(repo), target="exec-branch")
    result = lookup(local_head)
    assert result == pr_head
    assert _choose(local_head, result) != TEST_SOURCE_CI_HEAD


@pytest.mark.parametrize("pr_head", [None, ""])
def test_unreadable_pr_head_is_rejected(tmp_path: Path, pr_head: str | None) -> None:
    repo, local_head = _init_repo(tmp_path)
    lookup = _PrHeadCiLookup(lambda _t: pr_head, str(repo), target="exec-branch")
    result = lookup(local_head)
    assert result == pr_head
    assert _choose(local_head, result) != TEST_SOURCE_CI_HEAD


def test_unknown_pr_head_sha_is_rejected(tmp_path: Path) -> None:
    repo, local_head = _init_repo(tmp_path)
    unknown = "f" * 40
    lookup = _PrHeadCiLookup(lambda _t: unknown, str(repo), target="exec-branch")
    result = lookup(local_head)
    assert result == unknown
    assert _choose(local_head, result) != TEST_SOURCE_CI_HEAD


def test_diverged_pr_head_is_rejected(tmp_path: Path) -> None:
    repo, _base = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "pr-side")
    pr_head = _write_and_commit(repo, {"holon-knowledge/ledger/pr.jsonl": '{"pr": 1}\n'}, "pr side")
    _git(repo, "checkout", "main")
    local_head = _write_and_commit(repo, {"holon-knowledge/ledger/local.jsonl": '{"local": 1}\n'}, "local side")
    lookup = _PrHeadCiLookup(lambda _t: pr_head, str(repo), target="exec-branch")
    result = lookup(local_head)
    assert result == pr_head
    assert _choose(local_head, result) != TEST_SOURCE_CI_HEAD


def test_pr_head_ahead_of_local_head_is_rejected(tmp_path: Path) -> None:
    repo, local_head = _init_repo(tmp_path)
    pr_head = _write_and_commit(repo, {"holon-knowledge/ledger/ahead.jsonl": '{"ahead": 1}\n'}, "pr ahead")
    _git(repo, "checkout", local_head)
    lookup = _PrHeadCiLookup(lambda _t: pr_head, str(repo), target="exec-branch")
    result = lookup(local_head)
    assert result == pr_head
    assert _choose(local_head, result) != TEST_SOURCE_CI_HEAD


def test_pr_head_reachable_only_via_second_parent_is_rejected(tmp_path: Path) -> None:
    repo, _base = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "second-parent")
    pr_head = _write_and_commit(repo, {"holon-knowledge/ledger/second.jsonl": '{"second": 1}\n'}, "second parent")
    _git(repo, "checkout", "main")
    _write_and_commit(repo, {"holon-knowledge/ledger/first.jsonl": '{"first": 1}\n'}, "first parent")
    _git(repo, "merge", "--no-ff", "second-parent", "-m", "merge second")
    local_head = _git(repo, "rev-parse", "HEAD")
    lookup = _PrHeadCiLookup(lambda _t: pr_head, str(repo), target="exec-branch")
    result = lookup(local_head)
    assert result == pr_head
    assert _choose(local_head, result) != TEST_SOURCE_CI_HEAD


def test_ledger_commit_already_pushed_past_stale_pr_head_is_rejected(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    local_head = _write_and_commit(repo, {"holon-knowledge/ledger/reviews.jsonl": '{"id": 1}\n'}, "pushed ledger")
    _git(repo, "update-ref", "refs/remotes/origin/exec-branch", local_head)
    lookup = _PrHeadCiLookup(lambda _t: pr_head, str(repo), target="exec-branch")
    result = lookup(local_head)
    assert result == pr_head
    assert _choose(local_head, result) != TEST_SOURCE_CI_HEAD
