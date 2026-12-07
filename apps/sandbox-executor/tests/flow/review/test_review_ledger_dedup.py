import shutil
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, run_review_loop
from sandbox_executor.flow.review.records import _record_reviewer_rows, find_duplicate_review_rows
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ledger.fragments import iter_fragment_files
from sandbox_executor.review_ensemble import (
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
)

from tests.flow.github.fake_github import FakeGitHub, merge_view
from tests.flow.helpers import REAL_EXECUTIONS_LEDGER, _ledger_fingerprint, _verified_diff


@pytest.fixture(autouse=True)
def _guard_real_ledger():
    before = _ledger_fingerprint(REAL_EXECUTIONS_LEDGER)
    yield
    assert _ledger_fingerprint(REAL_EXECUTIONS_LEDGER) == before, "Real executions.jsonl was modified"


def _two_reviewer_results() -> list[ReviewerResult]:
    approved = ReviewerResult.completed(
        1,
        "agent-a",
        "model-a",
        "r1.md",
        "clean",
        ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts(), ()),
    )
    findings = (
        ReviewFinding("important", "src/app.py", 12, "Missing validation"),
        ReviewFinding("nit", "src/app.py", 24, "Rename helper"),
    )
    changes_requested = ReviewerResult.completed(
        2,
        "agent-b",
        "model-b",
        "r2.md",
        "changes requested",
        ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(important=1, nit=1), findings),
    )
    return [approved, changes_requested]


def _run_single_iteration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ledger_file: str | None = None,
) -> tuple[str, Path]:
    review_target = "I-100-intent/P-200-plan/E-300-exec/_"
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch=review_target, dry_run=False)
    ctx.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.SUCCESS,
        payload={"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0},
    )
    github = FakeGitHub(standing_view=merge_view())
    with monkeypatch.context() as mp, _verified_diff():
        mp.setattr(shutil, "which", lambda *_, **__: None)
        run_review_loop(
            ctx,
            auto_pr=False,
            skip_post=True,
            max_iterations=1,
            ensemble_size=2,
            run_ensemble_fn=lambda *_a, **_kw: _two_reviewer_results(),
            ledger_file=ledger_file,
            github=github,
        )
    return review_target, tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"


def _assert_single_write_iteration_rows(rows: list[dict[str, Any]], review_target: str) -> None:
    eval_rows = [
        row
        for row in rows
        if str(row.get("action_id", "")).startswith("ACT-REV") and "review-loop" in (row.get("labels") or [])
    ]
    reviewer_rows = [
        row
        for row in rows
        if str(row.get("action_id", "")).startswith("ACT-REV") and "reviewer" in (row.get("labels") or [])
    ]
    finding_rows = [
        row
        for row in rows
        if str(row.get("action_id", "")).startswith("ACT-FIND") and "finding" in (row.get("labels") or [])
    ]
    assert len(eval_rows) == 1
    assert len(reviewer_rows) == 2
    assert [row["review_reviewer_index"] for row in reviewer_rows] == [1, 2]
    assert len(finding_rows) == 2
    assert [row["review_finding_ids"] for row in finding_rows] == [["FIND-R2-001-01"], ["FIND-R2-001-02"]]
    assert find_duplicate_review_rows(rows, review_target=review_target) == []


def _review_action_row(
    action_id: str,
    target: str,
    iteration: int,
    reviewer_index: int,
    finding_ids: list[str] | None,
) -> dict[str, Any]:
    kind = "finding" if action_id.startswith("ACT-FIND") else "reviewer"
    return {
        "action_id": action_id,
        "entry_type": "action",
        "action_origin": "pr_review",
        "target": target,
        "review_iteration": iteration,
        "review_reviewer_index": reviewer_index,
        "review_finding_ids": finding_ids,
        "labels": ["review", kind],
    }


def test_single_iteration_writes_expected_rows_once_to_canonical_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review_target, canonical_ledger = _run_single_iteration(tmp_path, monkeypatch, ledger_file=None)

    rows = read_merged_rows(str(canonical_ledger))
    _assert_single_write_iteration_rows(rows, review_target)


def test_scratch_ledger_run_isolates_reviewer_and_finding_rows_from_canonical_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch_ledger = tmp_path / "scratch" / "executions.jsonl"
    review_target, canonical_ledger = _run_single_iteration(
        tmp_path, monkeypatch, ledger_file=str(scratch_ledger)
    )

    scratch_rows = read_merged_rows(str(scratch_ledger))
    _assert_single_write_iteration_rows(scratch_rows, review_target)
    assert read_merged_rows(str(canonical_ledger)) == []
    assert list(iter_fragment_files(str(canonical_ledger))) == []
    assert not canonical_ledger.exists()


def test_record_reviewer_rows_defaults_to_canonical_ledger_when_exec_file_omitted(tmp_path: Path) -> None:
    review_target = "I-100-intent/P-200-plan/E-300-exec/_"
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch=review_target, dry_run=False)
    canonical_ledger = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"

    _record_reviewer_rows(ctx, review_target, 1, _two_reviewer_results())

    rows = read_merged_rows(str(canonical_ledger))
    reviewer_rows = [row for row in rows if "reviewer" in (row.get("labels") or [])]
    finding_rows = [row for row in rows if "finding" in (row.get("labels") or [])]
    assert len(reviewer_rows) == 2
    assert len(finding_rows) == 2
    assert find_duplicate_review_rows(rows, review_target=review_target) == []


def test_find_duplicate_review_rows_flags_duplicate_reviewer_rows_with_and_without_findings() -> None:
    target = "I-100/P-200/E-300/_"
    rows = [
        _review_action_row("ACT-REV-1", target, 1, 1, None),
        _review_action_row("ACT-REV-2", target, 1, 1, None),
        _review_action_row("ACT-REV-3", target, 1, 2, ["FIND-R2-001-01"]),
        _review_action_row("ACT-REV-4", target, 1, 2, ["FIND-R2-001-01"]),
    ]

    duplicates = find_duplicate_review_rows(rows, review_target=target)

    assert duplicates == [
        {
            "kind": "reviewer",
            "target": target,
            "review_iteration": 1,
            "review_reviewer_index": 1,
            "finding_id": None,
            "count": 2,
            "action_ids": ["ACT-REV-1", "ACT-REV-2"],
        },
        {
            "kind": "reviewer",
            "target": target,
            "review_iteration": 1,
            "review_reviewer_index": 2,
            "finding_id": "FIND-R2-001-01",
            "count": 2,
            "action_ids": ["ACT-REV-3", "ACT-REV-4"],
        },
    ]


def test_find_duplicate_review_rows_flags_duplicate_finding_rows() -> None:
    target = "I-100/P-200/E-300/_"
    rows = [
        _review_action_row("ACT-FIND-1", target, 2, 2, ["FIND-R2-002-01"]),
        _review_action_row("ACT-FIND-2", target, 2, 2, ["FIND-R2-002-01"]),
    ]

    duplicates = find_duplicate_review_rows(rows, review_target=target)

    assert duplicates == [
        {
            "kind": "finding",
            "target": target,
            "review_iteration": 2,
            "review_reviewer_index": 2,
            "finding_id": "FIND-R2-002-01",
            "count": 2,
            "action_ids": ["ACT-FIND-1", "ACT-FIND-2"],
        }
    ]


def test_find_duplicate_review_rows_allows_distinct_targets_iterations_reviewers_and_findings() -> None:
    rows = [
        _review_action_row("ACT-REV-1", "target-a", 1, 1, ["FIND-R1-001-01"]),
        _review_action_row("ACT-REV-2", "target-b", 1, 1, ["FIND-R1-001-01"]),
        _review_action_row("ACT-REV-3", "target-a", 2, 1, ["FIND-R1-001-01"]),
        _review_action_row("ACT-REV-4", "target-a", 1, 2, ["FIND-R1-001-01"]),
        _review_action_row("ACT-FIND-1", "target-a", 1, 1, ["FIND-R1-001-01"]),
        _review_action_row("ACT-FIND-2", "target-a", 1, 1, ["FIND-R1-001-02"]),
    ]

    assert find_duplicate_review_rows(rows) == []


def test_find_duplicate_review_rows_filters_by_review_target() -> None:
    rows = [
        _review_action_row("ACT-FIND-1", "target-a", 1, 1, ["FIND-R1-001-01"]),
        _review_action_row("ACT-FIND-2", "target-a", 1, 1, ["FIND-R1-001-01"]),
        _review_action_row("ACT-FIND-3", "target-b", 1, 1, ["FIND-R1-001-01"]),
    ]

    assert find_duplicate_review_rows(rows, review_target="target-b") == []
    assert len(find_duplicate_review_rows(rows, review_target="target-a")) == 1
