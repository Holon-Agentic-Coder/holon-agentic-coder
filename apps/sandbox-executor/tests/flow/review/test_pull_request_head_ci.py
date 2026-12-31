from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.head_test_evidence import (
    TEST_SOURCE_CI_HEAD,
    HeadEvidenceDecisionInput,
    choose_evidence,
)
from sandbox_executor.flow.review.pull_request_head_ci import (
    _pr_head_covers_local,
    _pull_request_head_lookup,
    _PullRequestHeadCi,
)

from tests.flow.helpers import _git


def _init_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "src/app.py")
    _git(repo, "commit", "-q", "-m", "feat: initial")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_file(repo: Path, rel: str, content: str, message: str) -> str:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(repo, "add", "--", rel)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _green_ci() -> dict[str, Any]:
    return {
        "source": "github_cli",
        "total": 1,
        "passed": 1,
        "failed": 0,
        "pending": 0,
        "all_passed": True,
    }


def _evidence_source(pr_head_sha: str | None, local_head: str) -> str:
    return choose_evidence(
        HeadEvidenceDecisionInput(
            ci_status=_green_ci(),
            stage_3_evidence=(None, False),
            stage_3_head="",
            current_head=local_head,
            pr_head_sha=pr_head_sha,
        )
    )


def _assert_rejected(repo: Path, pr_head_sha: str | None, local_head: str) -> None:
    calls: list[str] = []

    def read(target: str) -> str | None:
        calls.append(target)
        return pr_head_sha

    lookup = _PullRequestHeadCi(read, "branch", str(repo))

    assert _pr_head_covers_local(str(repo), pr_head_sha, local_head) is False
    first = lookup(local_head)
    second = lookup(local_head)
    assert first == pr_head_sha
    assert second == pr_head_sha
    assert len(calls) == 2
    assert _evidence_source(first, local_head) != TEST_SOURCE_CI_HEAD


def test_equal_head_covers_local_and_caches(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    calls: list[str] = []

    def read(target: str) -> str:
        calls.append(target)
        return head

    lookup = _PullRequestHeadCi(read, "branch", str(repo))

    assert _pr_head_covers_local(str(repo), head, head) is True
    assert lookup(head) == head
    assert lookup(head) == head
    assert calls == ["branch"]
    assert _evidence_source(lookup(head), head) == TEST_SOURCE_CI_HEAD


@pytest.mark.parametrize("ledger_commits", [1, 2], ids=["one-ledger-commit", "two-ledger-commits"])
def test_ledger_only_commits_ahead_cover_local_and_cache_per_head(tmp_path: Path, ledger_commits: int) -> None:
    repo, pr_head = _init_repo(tmp_path)
    local_head = pr_head
    for index in range(1, ledger_commits + 1):
        local_head = _commit_file(
            repo,
            "holon-knowledge/ledger/executions.jsonl",
            f'{{"execution_id": "E-{index}"}}\n',
            f"chore(review): ledger {index}",
        )
    calls: list[str] = []

    def read(target: str) -> str:
        calls.append(target)
        return pr_head

    lookup = _PullRequestHeadCi(read, "branch", str(repo))

    assert _pr_head_covers_local(str(repo), pr_head, local_head) is True
    assert lookup(local_head) == local_head
    assert lookup(local_head) == local_head
    assert calls == ["branch"]
    assert _evidence_source(lookup(local_head), local_head) == TEST_SOURCE_CI_HEAD

    next_head = _commit_file(
        repo,
        "holon-knowledge/ledger/executions.jsonl",
        '{"execution_id": "E-next"}\n',
        "chore(review): ledger next",
    )
    assert lookup(next_head) == next_head
    assert calls == ["branch", "branch"]


def test_code_commit_alone_is_rejected(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    local_head = _commit_file(repo, "src/app.py", "VALUE = 2\n", "fix: change code")

    _assert_rejected(repo, pr_head, local_head)


def test_mixed_code_and_ledger_commit_is_rejected(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text('{"execution_id": "E-mixed"}\n', encoding="utf-8")
    _git(repo, "add", "src/app.py", "holon-knowledge/ledger/executions.jsonl")
    _git(repo, "commit", "-q", "-m", "fix: mixed commit")
    local_head = _git(repo, "rev-parse", "HEAD")

    _assert_rejected(repo, pr_head, local_head)


def test_code_change_followed_by_revert_is_rejected(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    code_head = _commit_file(repo, "src/app.py", "VALUE = 2\n", "fix: temporary change")
    _git(repo, "revert", "--no-edit", code_head)
    local_head = _git(repo, "rev-parse", "HEAD")

    assert _git(repo, "rev-parse", f"{pr_head}^{{tree}}") == _git(repo, "rev-parse", f"{local_head}^{{tree}}")
    _assert_rejected(repo, pr_head, local_head)


def test_merge_commit_with_only_ledger_changes_is_rejected(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "side")
    _commit_file(repo, "holon-knowledge/ledger/side.jsonl", '{"side": 1}\n', "chore: side ledger")
    _git(repo, "checkout", "-q", "main")
    _commit_file(repo, "holon-knowledge/ledger/main.jsonl", '{"main": 1}\n', "chore: main ledger")
    _git(repo, "merge", "-q", "--no-ff", "side", "-m", "merge ledger side")
    local_head = _git(repo, "rev-parse", "HEAD")

    _assert_rejected(repo, pr_head, local_head)


def test_empty_commit_is_rejected(tmp_path: Path) -> None:
    repo, pr_head = _init_repo(tmp_path)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "chore: empty")
    local_head = _git(repo, "rev-parse", "HEAD")

    _assert_rejected(repo, pr_head, local_head)


@pytest.mark.parametrize("pr_head", [None, ""], ids=["none", "empty"])
def test_unreadable_pr_head_is_rejected(tmp_path: Path, pr_head: str | None) -> None:
    repo, local_head = _init_repo(tmp_path)

    _assert_rejected(repo, pr_head, local_head)


def test_unknown_pr_head_sha_is_rejected(tmp_path: Path) -> None:
    repo, local_head = _init_repo(tmp_path)

    _assert_rejected(repo, "deadbeef" * 5, local_head)


def test_sibling_branch_pr_head_is_rejected(tmp_path: Path) -> None:
    repo, _base = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "sibling")
    sibling_head = _commit_file(repo, "holon-knowledge/ledger/sibling.jsonl", '{"s": 1}\n', "chore: sibling")
    _git(repo, "checkout", "-q", "main")
    local_head = _commit_file(repo, "holon-knowledge/ledger/main.jsonl", '{"m": 1}\n', "chore: main")

    _assert_rejected(repo, sibling_head, local_head)


def test_pr_head_ahead_of_local_head_is_rejected(tmp_path: Path) -> None:
    repo, local_head = _init_repo(tmp_path)
    pr_head = _commit_file(repo, "holon-knowledge/ledger/ahead.jsonl", '{"a": 1}\n', "chore: ahead")
    _git(repo, "checkout", "-q", local_head)

    _assert_rejected(repo, pr_head, local_head)


def test_pr_head_reachable_only_via_second_parent_is_rejected(tmp_path: Path) -> None:
    repo, _base = _init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "pr-side")
    pr_head = _commit_file(repo, "holon-knowledge/ledger/pr.jsonl", '{"p": 1}\n', "chore: pr side")
    _git(repo, "checkout", "-q", "main")
    _commit_file(repo, "holon-knowledge/ledger/main.jsonl", '{"m": 1}\n', "chore: main side")
    _git(repo, "merge", "-q", "--no-ff", "pr-side", "-m", "merge pr-side")
    local_head = _commit_file(repo, "holon-knowledge/ledger/after.jsonl", '{"a": 2}\n', "chore: after merge")

    _assert_rejected(repo, pr_head, local_head)


def test_missing_repo_dir_rejects_different_heads(tmp_path: Path) -> None:
    missing = str(tmp_path / "missing")

    assert _pr_head_covers_local(missing, "aaa", "bbb") is False
    assert _pr_head_covers_local(missing, "aaa", "aaa") is True


def test_pull_request_head_lookup_selects_branch_fallback(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    seen_targets: list[str] = []

    def read(target: str) -> str:
        seen_targets.append(target)
        return head

    context = FlowContext(repo_dir=str(repo), execution_branch="exec-branch", intent_branch="intent-branch")
    lookup = _pull_request_head_lookup(str(repo), read, "", context)

    assert lookup(head) == head
    assert seen_targets == ["exec-branch"]
