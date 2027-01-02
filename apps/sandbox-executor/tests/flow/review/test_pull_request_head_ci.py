from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.targeted_test_mode import NOT_MEASURED
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.head_test_evidence import TEST_SOURCE_CI_HEAD
from sandbox_executor.flow.review.local_tests import _ReviewTestGate
from sandbox_executor.flow.review.pull_request_head_ci import _pr_head_covers_local_head, _PrHeadCiLookup
from sandbox_executor.git import run_git

from tests.flow.helpers import _git


def _init_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    ledger_dir = repo / "holon-knowledge" / "ledger"
    ledger_dir.mkdir(parents=True)
    (ledger_dir / "executions.jsonl").write_text("", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_ledger(repo: Path, label: str, filename: str = "executions.jsonl") -> str:
    ledger = repo / "holon-knowledge" / "ledger" / filename
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"entry_type": "action", "action": label}) + "\n")
    _git(repo, "add", "--", f"holon-knowledge/ledger/{filename}")
    _git(repo, "commit", "-q", "-m", f"chore(review): {label}")
    return _git(repo, "rev-parse", "HEAD")


def _commit_code(repo: Path, content: str, message: str = "feat: change code") -> str:
    (repo / "src" / "app.py").write_text(content, encoding="utf-8")
    _git(repo, "add", "--", "src/app.py")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _green_pr_ci() -> dict[str, Any]:
    return {
        "source": "github_cli",
        "all_passed": True,
        "total": 1,
        "passed": 1,
        "failed": 0,
        "pending": 0,
        "skipped": 0,
        "checks": [{"name": "unit (ubuntu-latest)", "bucket": "pass", "state": "SUCCESS"}],
    }


def _gate_evidence(
    repo: Path, pr_head: str | None, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    local_runs: list[tuple[str, dict[str, Any]]] = []

    def stub_measure(repo_dir: str, **targeted: Any) -> Any:
        local_runs.append((repo_dir, targeted))
        return NOT_MEASURED

    monkeypatch.setattr(local_tests, "run_git", run_git)
    monkeypatch.setattr(local_tests, "run_measurement", stub_measure)
    context = FlowContext(
        intent_data={"slug": "test", "target_branch": "main"},
        target_worktree=str(repo),
        execution_branch="I-1-test/P-1/E-1/_",
        targeted_review_tests=True,
    )
    gate = _ReviewTestGate(context, str(repo), pr_head=lambda _target: pr_head, target="I-1-test/P-1/E-1/_")
    ci_status = _green_pr_ci()
    gate.evidence(ci_status)
    return ci_status, local_runs


@pytest.mark.parametrize("ledger_commits", [0, 1, 2], ids=["equal-head", "one-ledger-commit", "two-ledger-commits"])
def test_pr_head_covers_equal_or_ledger_ahead_local_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ledger_commits: int
) -> None:
    repo, pr_head = _init_repo(tmp_path)
    local_head = pr_head
    for index in range(1, ledger_commits + 1):
        local_head = _commit_ledger(repo, f"ledger-{index}")

    calls: list[str] = []

    def reader(target: str) -> str:
        calls.append(target)
        return pr_head

    lookup = _PrHeadCiLookup(str(repo), reader, "branch")
    assert lookup(local_head) == local_head
    assert lookup(local_head) == local_head
    assert calls == ["branch"]

    ci_status, local_runs = _gate_evidence(repo, pr_head, monkeypatch)
    assert ci_status["test_source"] == TEST_SOURCE_CI_HEAD
    assert ci_status["test_head_sha"] == local_head
    assert local_runs == []


@pytest.mark.parametrize("initial_response", [None, "0" * 40], ids=["none-first", "non-covering-first"])
def test_lookup_retries_uncached_non_covering_reads_and_caches_once_covered(
    tmp_path: Path, initial_response: str | None
) -> None:
    repo, pr_head = _init_repo(tmp_path)
    local_head = _commit_ledger(repo, "ledger-1")
    responses: list[str | None] = [initial_response, pr_head]
    reads = 0

    def reader(_target: str) -> str | None:
        nonlocal reads
        reads += 1
        return responses.pop(0) if responses else pr_head

    lookup = _PrHeadCiLookup(str(repo), reader, "branch")
    assert lookup(local_head) == initial_response
    assert lookup(local_head) == local_head
    assert lookup(local_head) == local_head
    assert reads == 2


def _code_only_ahead(repo: Path, pr_head: str) -> tuple[str | None, str]:
    return pr_head, _commit_code(repo, "x = 2\n")


def _code_and_ledger_same_commit(repo: Path, pr_head: str) -> tuple[str | None, str]:
    (repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"entry_type": "action", "action": "mixed"}) + "\n")
    _git(repo, "add", "--", "src/app.py", "holon-knowledge/ledger/executions.jsonl")
    _git(repo, "commit", "-q", "-m", "mixed code and ledger")
    return pr_head, _git(repo, "rev-parse", "HEAD")


def _code_then_revert(repo: Path, pr_head: str) -> tuple[str | None, str]:
    code_sha = _commit_code(repo, "x = 2\n")
    _git(repo, "revert", "--no-edit", code_sha)
    return pr_head, _git(repo, "rev-parse", "HEAD")


def _code_then_revert_then_ledger(repo: Path, pr_head: str) -> tuple[str | None, str]:
    _code_then_revert(repo, pr_head)
    return pr_head, _commit_ledger(repo, "after-revert")


def _merge_of_ledger_side_branch(repo: Path, pr_head: str) -> tuple[str | None, str]:
    _git(repo, "checkout", "-q", "-b", "side")
    _commit_ledger(repo, "side-ledger", filename="side.jsonl")
    _git(repo, "checkout", "-q", "main")
    _commit_ledger(repo, "main-ledger")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    return pr_head, _git(repo, "rev-parse", "HEAD")


def _unreadable_none(_repo: Path, _pr_head: str) -> tuple[str | None, str]:
    return None, _git(_repo, "rev-parse", "HEAD")


def _unreadable_empty(_repo: Path, _pr_head: str) -> tuple[str | None, str]:
    return "", _git(_repo, "rev-parse", "HEAD")


def _unknown_pr_head(repo: Path, _pr_head: str) -> tuple[str | None, str]:
    return "a" * 40, _commit_ledger(repo, "ledger-over-unknown")


def _diverged_pr_head(repo: Path, pr_head: str) -> tuple[str | None, str]:
    _git(repo, "checkout", "-q", "-b", "remote-pr", pr_head)
    remote_sha = _commit_ledger(repo, "remote-only")
    _git(repo, "checkout", "-q", "main")
    local_sha = _commit_ledger(repo, "local-only")
    return remote_sha, local_sha


def _pr_head_ahead_of_local(repo: Path, pr_head: str) -> tuple[str | None, str]:
    _git(repo, "checkout", "-q", "-b", "remote-pr", pr_head)
    remote_sha = _commit_ledger(repo, "remote-ahead")
    _git(repo, "checkout", "-q", "main")
    return remote_sha, pr_head


def _pr_head_only_via_second_parent(repo: Path, pr_head: str) -> tuple[str | None, str]:
    _git(repo, "checkout", "-q", "-b", "side", pr_head)
    second_parent_pr = _commit_ledger(repo, "side-pr-head", filename="side.jsonl")
    _git(repo, "checkout", "-q", "main")
    _commit_ledger(repo, "main-ledger")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge pr head as second parent", "side")
    return second_parent_pr, _git(repo, "rev-parse", "HEAD")


def _empty_commit_ahead(repo: Path, pr_head: str) -> tuple[str | None, str]:
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty commit")
    return pr_head, _git(repo, "rev-parse", "HEAD")


DISALLOWED_TOPOLOGIES: dict[str, Callable[[Path, str], tuple[str | None, str]]] = {
    "code-only": _code_only_ahead,
    "code-and-ledger-same-commit": _code_and_ledger_same_commit,
    "code-then-revert": _code_then_revert,
    "code-then-revert-then-ledger": _code_then_revert_then_ledger,
    "merge-commit": _merge_of_ledger_side_branch,
    "unreadable-none": _unreadable_none,
    "unreadable-empty": _unreadable_empty,
    "unknown-pr-head": _unknown_pr_head,
    "diverged-pr-head": _diverged_pr_head,
    "pr-head-ahead-of-local": _pr_head_ahead_of_local,
    "pr-head-second-parent-only": _pr_head_only_via_second_parent,
    "empty-commit": _empty_commit_ahead,
}


@pytest.mark.parametrize("setup", list(DISALLOWED_TOPOLOGIES.values()), ids=list(DISALLOWED_TOPOLOGIES))
def test_disallowed_topologies_never_count_pr_head_ci_as_local_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[Path, str], tuple[str | None, str]],
) -> None:
    repo, base_head = _init_repo(tmp_path)
    pr_head, local_head = setup(repo, base_head)

    assert _pr_head_covers_local_head(str(repo), pr_head, local_head) is False

    ci_status, _local_runs = _gate_evidence(repo, pr_head, monkeypatch)
    assert ci_status["test_source"] != TEST_SOURCE_CI_HEAD
