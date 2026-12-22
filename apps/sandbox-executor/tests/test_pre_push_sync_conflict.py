import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import ledger_commit_retry
from sandbox_executor.entrypoint.executor import seams, sync_and_reconcile_pre_push
from sandbox_executor.entrypoint.sync_conflict import (
    SYNC_CONFLICT_STATUS,
    record_sync_failure,
    superseding_failure_row,
    sync_conflict_paths,
)
from sandbox_executor.flow import FlowContext, FlowStage
from sandbox_executor.flow.stages.review import run_review_stage
from sandbox_executor.flow.stages.sync_conflict import sync_conflict_result
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger import read_merged_rows, read_merged_text
from sandbox_executor.ledger.order import parse_created_at, utc_now_z

from tests.repo_templates import copy_template, shared_template
from tests.shallow_wrapper_helpers import checked_git

LEDGER = "holon-knowledge/ledger/executions.jsonl"
EXEC_BRANCH = "I-1-x/P-2-a-b/E-3-a-b/_"


def commit_file(repo: Path, name: str, text: str, message: str) -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", message)


def _build_repos(root: Path) -> None:
    remote = root / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    clones = []
    for name in ("work", "peer"):
        clone = root / name
        subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True, capture_output=True)
        for key, value in (("user.email", "t@holon.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
            checked_git(clone, "config", key, value)
        clones.append(clone)
    work, peer = clones
    checked_git(work, "checkout", "-q", "-b", "main")
    commit_file(work, "code.py", "x = 0\n", "base")
    commit_file(work, LEDGER, json.dumps({"execution_id": "E-base"}) + "\n", "ledger")
    checked_git(work, "push", "-q", "origin", "main")
    checked_git(peer, "pull", "-q", "origin", "main")
    checked_git(work, "checkout", "-q", "-b", "feature")


@pytest.fixture
def repos(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    copy_template(shared_template(tmp_path_factory, "pre-push-sync-conflict", _build_repos)[0], tmp_path)
    return tmp_path / "work", tmp_path / "peer"


def advance_main(work: Path, peer: Path, name: str, text: str | None) -> None:
    if text is None:
        checked_git(peer, "rm", "-q", name)
        checked_git(peer, "commit", "-q", "-m", f"delete {name}")
    else:
        commit_file(peer, name, text, f"change {name}")
    checked_git(peer, "push", "-q", "origin", "main")
    checked_git(work, "fetch", "-q", "origin")


def test_non_ledger_conflict_keeps_the_branch_and_records_a_sync_conflict_row(repos: tuple[Path, Path]) -> None:
    work, peer = repos
    commit_file(work, "code.py", "x = 1\n", "executor edit")
    plan_tip = checked_git(work, "rev-parse", "HEAD~1")
    advance_main(work, peer, "code.py", None)

    ok, message = sync_and_reconcile_pre_push(str(work))

    assert not ok
    assert "Non-ledger merge conflicts detected" in message
    assert sync_conflict_paths(message) == ("code.py",)
    assert checked_git(work, "status", "--porcelain") == ""
    subprocess.run(["git", "merge-base", "--is-ancestor", plan_tip, "HEAD"], cwd=work, check=True)
    assert checked_git(work, "rev-list", "--merges", "HEAD") == ""

    ledger_dir = work / "holon-knowledge" / "ledger"
    exec_entry = {"execution_id": "E-3", "status": "success", "ledger_revision": 1}
    repo_at_work = GitRepository(str(work), runner=seams.run_cmd)
    assert record_sync_failure(repo_at_work, exec_entry, "E-3", str(ledger_dir), message) is True
    row = read_merged_rows(str(work / LEDGER))[-1]
    assert row["status"] == SYNC_CONFLICT_STATUS
    assert row["conflicted_paths"] == ["code.py"]
    assert row["ledger_revision"] == 2
    assert checked_git(work, "status", "--porcelain") == ""
    assert checked_git(work, "show", "HEAD:code.py") == "x = 1"


def test_other_sync_failures_still_record_a_failure_and_do_not_publish(repos: tuple[Path, Path]) -> None:
    work, _ = repos
    exec_entry = {"execution_id": "E-3", "status": "success", "ledger_revision": 1}
    repo_at_work = GitRepository(str(work), runner=seams.run_cmd)
    published = record_sync_failure(
        repo_at_work, exec_entry, "E-3", str(work / "holon-knowledge" / "ledger"), "Failed to reconcile ledger"
    )
    assert published is False
    row = read_merged_rows(str(work / LEDGER))[-1]
    assert row["status"] == "failure"
    assert "conflicted_paths" not in row
    assert row == {**row, **superseding_failure_row(exec_entry, row["summary"]), "created_at": row["created_at"]}


def test_a_commit_that_fails_once_still_commits_the_failure_row_and_leaves_a_clean_tree(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    work, _ = repos
    repo = GitRepository(str(work))
    real_commit = repo.commit
    commit_calls: list[str] = []

    def commit_failing_once(message: str, **kwargs: bool) -> subprocess.CompletedProcess[str]:
        commit_calls.append(message)
        if len(commit_calls) == 1:
            return subprocess.CompletedProcess(["git", "commit"], 128, "", "fatal: Unable to create index.lock: EAGAIN")
        return real_commit(message, **kwargs)

    sleeps: list[float] = []
    monkeypatch.setattr(repo, "commit", commit_failing_once)
    monkeypatch.setattr(ledger_commit_retry, "LEDGER_COMMIT_BACKOFF", ledger_commit_retry.Backoff(sleep=sleeps.append))
    exec_entry = {"execution_id": "E-3", "status": "success", "ledger_revision": 1}

    resumable = record_sync_failure(repo, exec_entry, "E-3", str(work / "holon-knowledge" / "ledger"), "git exit 128")

    assert resumable is False
    assert len(commit_calls) == 2
    assert sleeps == [0.5]
    assert checked_git(work, "status", "--porcelain") == ""
    assert checked_git(work, "log", "-1", "--format=%s") == "execute: record sync failure for E-3"
    assert read_merged_rows(str(work / LEDGER))[-1]["status"] == "failure"


@pytest.mark.parametrize("status", ["failure", "over_budget", "decomposed"])
def test_conflict_after_a_non_success_execution_keeps_a_failure_and_does_not_publish(
    repos: tuple[Path, Path], status: str
) -> None:
    work, peer = repos
    commit_file(work, "code.py", "x = 1\n", "executor edit")
    advance_main(work, peer, "code.py", None)
    _, message = sync_and_reconcile_pre_push(str(work))
    exec_entry = {"execution_id": "E-3", "status": status, "ledger_revision": 1}

    ledger_dir = str(work / "holon-knowledge" / "ledger")
    repo_at_work = GitRepository(str(work), runner=seams.run_cmd)
    published = record_sync_failure(repo_at_work, exec_entry, "E-3", ledger_dir, message)

    assert published is False
    row = read_merged_rows(str(work / LEDGER))[-1]
    assert row["status"] == "failure"
    assert "conflicted_paths" not in row


def test_ledger_only_conflict_is_reconciled_without_a_sync_conflict_row(repos: tuple[Path, Path]) -> None:
    work, peer = repos
    commit_file(work, LEDGER, (work / LEDGER).read_text() + json.dumps({"execution_id": "E-feature"}) + "\n", "row")
    advance_main(work, peer, LEDGER, (peer / LEDGER).read_text() + json.dumps({"execution_id": "E-remote"}) + "\n")

    ok, message = sync_and_reconcile_pre_push(str(work))

    assert ok, message
    assert "Successfully reconciled" in message
    assert sync_conflict_paths(message) is None
    assert SYNC_CONFLICT_STATUS not in (read_merged_text(str(work / LEDGER)) or "")


def test_clean_sync_merges_without_a_sync_conflict_row(repos: tuple[Path, Path]) -> None:
    work, peer = repos
    commit_file(work, "mine.py", "y = 1\n", "executor edit")
    advance_main(work, peer, "other.py", "z = 1\n")

    ok, message = sync_and_reconcile_pre_push(str(work))

    assert ok
    assert message.startswith("Cleanly merged")
    assert SYNC_CONFLICT_STATUS not in (read_merged_text(str(work / LEDGER)) or "")


def stage_context(tmp_path: Path) -> FlowContext:
    return FlowContext(
        repo_dir=str(tmp_path),
        plan_branch="I-1-x/P-2-a-b/_",
        intent_data={"slug": "x"},
        agent="a",
        model="b",
        dry_run=True,
    )


def test_stage_resolves_a_sync_conflict_via_target_sync_or_fails_closed(tmp_path: Path) -> None:
    context = stage_context(tmp_path)
    context.execution_branch = EXEC_BRANCH
    row = {"status": SYNC_CONFLICT_STATUS, "conflicted_paths": ["code.py"]}
    payload = {"execution_id": "E-3", "execution_branch": EXEC_BRANCH, "status": SYNC_CONFLICT_STATUS}

    result = sync_conflict_result(context, "2026-01-01T00:00:00Z", row, payload)

    assert result is None
    assert row["status"] == "success"
    assert payload["status"] == "success"
    assert payload["sync_conflict_resolved"] is True
    assert payload["conflicted_paths"] == ["code.py"]
    review = run_review_stage(context)
    assert review.stage == FlowStage.REVIEW
    assert "Cannot run Review stage" not in (review.error or "")


def test_stage_ignores_other_statuses(tmp_path: Path) -> None:
    context = stage_context(tmp_path)
    for row in (None, {"status": "success"}, {"status": "failure"}):
        assert sync_conflict_result(context, "t", row, {"execution_branch": EXEC_BRANCH}) is None


def test_superseding_failure_row_stamps_a_z_created_at_not_earlier_than_the_base_row() -> None:
    base_row = {"execution_id": "E-3", "status": "success", "ledger_revision": 1, "created_at": utc_now_z()}

    row = superseding_failure_row(base_row, "summary")

    assert row["created_at"].endswith("Z")
    assert "+00:00" not in row["created_at"]
    assert parse_created_at(row["created_at"]) >= parse_created_at(base_row["created_at"])
    assert row["ledger_revision"] == 2
    unchanged_keys = set(base_row) - {"status", "summary", "created_at", "ledger_revision"}
    assert {key: row[key] for key in unchanged_keys} == {key: base_row[key] for key in unchanged_keys}
