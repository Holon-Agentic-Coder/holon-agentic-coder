from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from sandbox_executor import review_ensemble
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewFinding,
)

CLEAN = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts())
CLEAN_THREE = [ReviewerResult.completed(index, "a", "m", f"r{index}", "text", CLEAN) for index in (1, 2, 3)]


def test_serialize_and_deserialize_reviewer_result_roundtrip() -> None:
    parsed = ParsedTrailer(
        verdict=ReviewerVerdict.CHANGES_REQUESTED,
        counts=ReviewCounts(critical=1, important=0, nit=2),
        findings=(
            ReviewFinding("critical", "src/core.py", 42, "Buffer overflow"),
            ReviewFinding("nit", "README.md", None, "Typo in header"),
            ReviewFinding("nit", "tests/test_core.py", 10, "Style nit"),
        ),
    )
    original = ReviewerResult.completed(1, "fake-agent", "fake-model", "report.md", "trailer text", parsed)
    serialized = review_ensemble.serialize_reviewer_result(original)

    assert serialized["index"] == 1
    assert serialized["agent"] == "fake-agent"
    assert serialized["model"] == "fake-model"
    assert serialized["status"] == "COMPLETED"
    assert serialized["verdict"] == "CHANGES_REQUESTED"
    assert serialized["counts"] == {"critical": 1, "important": 0, "nit": 2}
    assert len(serialized["findings"]) == 3
    assert "elapsed_seconds" not in serialized

    restored = review_ensemble.deserialize_reviewer_result(serialized)
    assert restored.index == original.index
    assert restored.agent == original.agent
    assert restored.model == original.model
    assert restored.status == ReviewerStatus.COMPLETED
    assert restored.verdict == ReviewerVerdict.CHANGES_REQUESTED
    assert restored.counts.critical == 1
    assert restored.counts.important == 0
    assert restored.counts.nit == 2
    assert len(restored.findings) == 3
    assert restored.findings[0] == ReviewFinding("critical", "src/core.py", 42, "Buffer overflow")
    assert restored.findings[1] == ReviewFinding("nit", "README.md", None, "Typo in header")
    assert restored.elapsed_seconds is None


def test_serialize_and_deserialize_failed_reviewer_result_roundtrip() -> None:
    original = ReviewerResult.failed(2, "agent-x", "model-y", "report2.md", "runner crashed with code 137")
    serialized = review_ensemble.serialize_reviewer_result(original)

    assert serialized["status"] == "FAILED"
    assert serialized["verdict"] is None
    assert serialized["failure_reason"] == "runner crashed with code 137"
    assert "elapsed_seconds" not in serialized

    restored = review_ensemble.deserialize_reviewer_result(serialized)
    assert restored.index == 2
    assert restored.status == ReviewerStatus.FAILED
    assert restored.verdict is None
    assert restored.failure_reason == "runner crashed with code 137"
    assert restored.findings == ()
    assert restored.elapsed_seconds is None


def test_serialize_and_deserialize_elapsed_seconds_roundtrip() -> None:
    completed = replace(
        ReviewerResult.completed(1, "agent-a", "model-a", "r1.md", "text", CLEAN),
        elapsed_seconds=12.345,
    )
    failed = replace(
        ReviewerResult.failed(2, "agent-b", "model-b", "r2.md", "timed out"),
        elapsed_seconds=0.875,
    )

    serialized_completed = review_ensemble.serialize_reviewer_result(completed)
    serialized_failed = review_ensemble.serialize_reviewer_result(failed)
    assert serialized_completed["elapsed_seconds"] == 12.345
    assert serialized_failed["elapsed_seconds"] == 0.875

    restored_completed = review_ensemble.deserialize_reviewer_result(serialized_completed)
    restored_failed = review_ensemble.deserialize_reviewer_result(serialized_failed)
    assert restored_completed.elapsed_seconds == 12.345
    assert restored_failed.elapsed_seconds == 0.875


@pytest.mark.parametrize(
    "payload",
    [
        {"index": 1, "agent": "a", "model": "m", "status": "COMPLETED", "verdict": "APPROVED"},
        {"index": 1, "agent": "a", "model": "m", "status": "COMPLETED", "verdict": "APPROVED", "elapsed_seconds": None},
        {"index": 2, "agent": "a", "model": "m", "status": "FAILED", "failure_reason": "boom"},
        {"index": 2, "agent": "a", "model": "m", "status": "FAILED", "failure_reason": "boom", "elapsed_seconds": None},
    ],
)
def test_deserialize_legacy_payloads_without_elapsed_seconds(payload: dict[str, Any]) -> None:
    restored = review_ensemble.deserialize_reviewer_result(payload)
    assert restored.elapsed_seconds is None


@pytest.mark.parametrize("bad_elapsed", [True, False, "1.5", -0.1, float("nan"), float("inf"), float("-inf")])
def test_deserialize_reviewer_result_rejects_malformed_elapsed_seconds(bad_elapsed: Any) -> None:
    payload = {
        "index": 1,
        "agent": "a",
        "model": "m",
        "status": "COMPLETED",
        "verdict": "APPROVED",
        "elapsed_seconds": bad_elapsed,
    }
    with pytest.raises(ValueError, match="Invalid elapsed_seconds"):
        review_ensemble.deserialize_reviewer_result(payload)


def test_deserialize_reviewer_result_rejects_invalid_status() -> None:
    with pytest.raises(ValueError, match="Invalid reviewer status"):
        review_ensemble.deserialize_reviewer_result({"status": "RUNNING", "index": 1})


def test_deserialize_reviewer_result_rejects_invalid_verdict() -> None:
    with pytest.raises(ValueError, match="Invalid reviewer verdict"):
        review_ensemble.deserialize_reviewer_result({"status": "COMPLETED", "verdict": "MAYBE", "index": 1})


def test_deserialize_reviewer_result_rejects_completed_without_verdict() -> None:
    with pytest.raises(ValueError, match="Completed reviewer result missing verdict"):
        review_ensemble.deserialize_reviewer_result({"status": "COMPLETED", "index": 1})


def test_deserialize_reviewer_result_rejects_invalid_severity() -> None:
    payload = {
        "status": "COMPLETED",
        "verdict": "CHANGES_REQUESTED",
        "index": 1,
        "findings": [{"severity": "fatal", "file": "a.py", "summary": "oops"}],
    }
    with pytest.raises(ValueError, match="Invalid finding severity"):
        review_ensemble.deserialize_reviewer_result(payload)


def test_deserialize_reviewer_result_rejects_missing_file() -> None:
    payload = {
        "status": "COMPLETED",
        "verdict": "CHANGES_REQUESTED",
        "index": 1,
        "findings": [{"severity": "critical", "summary": "missing file"}],
    }
    with pytest.raises(ValueError, match="Finding missing target file path"):
        review_ensemble.deserialize_reviewer_result(payload)


def test_review_outcome_roundtrip() -> None:
    r1 = ReviewerResult.failed(1, "agent-1", "model-1", "", "timeout")
    parsed2 = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts(0, 0, 0), ())
    r2 = ReviewerResult.completed(2, "agent-2", "model-2", "rep2.md", "", parsed2)

    outcome = review_ensemble.serialize_review_outcome([r1, r2], ConsensusVerdict.FAILED, "one reviewer failed")
    assert outcome["ensemble_verdict"] == "FAILED"
    assert outcome["error"] == "one reviewer failed"
    assert len(outcome["reviewers"]) == 2

    restored_reviewers, verdict, error = review_ensemble.deserialize_review_outcome(outcome)
    assert len(restored_reviewers) == 2
    assert verdict == ConsensusVerdict.FAILED
    assert error == "one reviewer failed"
    assert restored_reviewers[0].status == ReviewerStatus.FAILED
    assert restored_reviewers[1].status == ReviewerStatus.COMPLETED


def test_review_outcome_roundtrip_preserves_mixed_elapsed_seconds() -> None:
    r1 = replace(ReviewerResult.completed(1, "agent-1", "model-1", "r1.md", "", CLEAN), elapsed_seconds=3.456)
    r2 = ReviewerResult.failed(2, "agent-2", "model-2", "r2.md", "undispatched")
    r3 = replace(ReviewerResult.failed(3, "agent-3", "model-3", "r3.md", "timeout"), elapsed_seconds=0.0)

    outcome = review_ensemble.serialize_review_outcome([r1, r2, r3], ConsensusVerdict.FAILED, "partial failure")
    assert outcome["reviewers"][0]["elapsed_seconds"] == 3.456
    assert "elapsed_seconds" not in outcome["reviewers"][1]
    assert outcome["reviewers"][2]["elapsed_seconds"] == 0.0

    restored, verdict, error = review_ensemble.deserialize_review_outcome(outcome)
    assert verdict is ConsensusVerdict.FAILED
    assert error == "partial failure"
    assert [r.elapsed_seconds for r in restored] == [3.456, None, 0.0]


def test_deserialize_review_outcome_fails_closed_on_corrupt_data() -> None:
    bad_data = {
        "ensemble_verdict": "APPROVED",
        "reviewers": [{"status": "NOT_A_STATUS"}],
    }
    reviewers, verdict, error = review_ensemble.deserialize_review_outcome(bad_data)
    assert reviewers == []
    assert verdict == ConsensusVerdict.FAILED
    assert "Malformed reviewer result" in (error or "")


def test_review_outcome_roundtrip_preserves_pending_ci() -> None:
    outcome = review_ensemble.serialize_review_outcome(CLEAN_THREE, ConsensusVerdict.PENDING_CI)
    assert outcome["ensemble_verdict"] == "PENDING_CI"

    restored_reviewers, verdict, error = review_ensemble.deserialize_review_outcome(outcome)
    assert len(restored_reviewers) == 3
    assert verdict is ConsensusVerdict.PENDING_CI
    assert error is None


def test_serialize_and_deserialize_copy_seconds_roundtrip() -> None:
    completed = replace(
        ReviewerResult.completed(1, "agent-a", "model-a", "r1.md", "text", CLEAN),
        copy_seconds=1.234,
    )
    failed = replace(
        ReviewerResult.failed(2, "agent-b", "model-b", "r2.md", "copy timed out"),
        copy_seconds=18.5,
    )

    serialized_completed = review_ensemble.serialize_reviewer_result(completed)
    serialized_failed = review_ensemble.serialize_reviewer_result(failed)
    assert serialized_completed["copy_seconds"] == 1.234
    assert serialized_failed["copy_seconds"] == 18.5

    restored_completed = review_ensemble.deserialize_reviewer_result(serialized_completed)
    restored_failed = review_ensemble.deserialize_reviewer_result(serialized_failed)
    assert restored_completed.copy_seconds == 1.234
    assert restored_failed.copy_seconds == 18.5

    outcome = review_ensemble.serialize_review_outcome([completed, failed], ConsensusVerdict.FAILED, "copy failed")
    restored, verdict, error = review_ensemble.deserialize_review_outcome(outcome)
    assert verdict is ConsensusVerdict.FAILED
    assert error == "copy failed"
    assert [r.copy_seconds for r in restored] == [1.234, 18.5]


@pytest.mark.parametrize(
    "payload",
    [
        {"index": 1, "agent": "a", "model": "m", "status": "COMPLETED", "verdict": "APPROVED"},
        {"index": 1, "agent": "a", "model": "m", "status": "COMPLETED", "verdict": "APPROVED", "copy_seconds": None},
        {"index": 2, "agent": "a", "model": "m", "status": "FAILED", "failure_reason": "boom"},
        {"index": 2, "agent": "a", "model": "m", "status": "FAILED", "failure_reason": "boom", "copy_seconds": None},
    ],
)
def test_deserialize_legacy_payloads_without_copy_seconds(payload: dict[str, Any]) -> None:
    restored = review_ensemble.deserialize_reviewer_result(payload)
    assert restored.copy_seconds is None


@pytest.mark.parametrize("bad_copy", [True, False, "1.5", -0.1, float("nan"), float("inf"), float("-inf")])
def test_deserialize_reviewer_result_rejects_malformed_copy_seconds(bad_copy: Any) -> None:
    payload = {
        "index": 1,
        "agent": "a",
        "model": "m",
        "status": "COMPLETED",
        "verdict": "APPROVED",
        "copy_seconds": bad_copy,
    }
    with pytest.raises(ValueError, match="Invalid copy_seconds"):
        review_ensemble.deserialize_reviewer_result(payload)
