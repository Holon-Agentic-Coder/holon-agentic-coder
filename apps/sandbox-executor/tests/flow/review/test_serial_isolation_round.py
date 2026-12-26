from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import review_ensemble
from sandbox_executor.budgets import Budgets, StageTimer, TurnBudgets
from sandbox_executor.flow import load_checkpoint, run_review_loop, save_checkpoint
from sandbox_executor.flow.review import local_tests, loop_iteration
from sandbox_executor.flow.review.stall_guard import _failed_isolation
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.review_ensemble import (
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewRequest,
    render_review_trailer,
    reviewer_report_rel,
    run_ensemble,
)
from sandbox_executor.review_isolation_failure import (
    EARLIER_REVIEWERS_ISOLATION_PREFIX,
    EARLIER_RUN_ISOLATION_PREFIX,
    ISOLATION_FAILURE_PREFIXES,
    is_isolation_failure_reason,
)
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.turns import TurnResult

from tests.review_fakes import FakeEnsemble, clean_reviewer, failed_reviewers
from tests.review_flow_repo import LEDGER
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

CLEAN_TRAILER = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts())


class _FakeRunner:
    def build_cmd(self, _model: str, _prompt_file: str, _intent_file: str, full_prompt: str) -> list[str]:
        return ["fake-agent", full_prompt]


def _writing_turn_runner(_cmd: list[str], **kwargs: Any) -> TurnResult:
    body = f"# Review\n\nLooks good.\n\n{render_review_trailer(CLEAN_TRAILER)}\n"
    Path(kwargs["watch_path"]).write_text(body, encoding="utf-8")
    return TurnResult(returncode=0)


def _serial_seams() -> dict[str, Any]:
    return {
        "template_text": "Review {target}.",
        "turn_runner": _writing_turn_runner,
        "runner_factory": lambda _agent: _FakeRunner(),
        "budgets": Budgets(turn=TurnBudgets(turn_seconds=3600.0, stall_seconds=0.0)),
        "stage_timer": StageTimer("review", 3600.0),
    }


def _forbid(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("the forbidden seam was reached")


def _fixed_reviewed_head(monkeypatch: pytest.MonkeyPatch, head_sha: str) -> None:
    monkeypatch.setattr(
        loop_iteration,
        "_resolve_reviewed_target",
        lambda *_args, **_kwargs: (ReviewTarget(EXEC_TARGET, EXEC_TARGET, head_sha), None),
    )


def _review_iterations(repo_dir: Path) -> set[Any]:
    rows = read_merged_rows(str(repo_dir / LEDGER))
    return {row["review_iteration"] for row in rows if row.get("review_iteration")}


def _drive_serial_isolation_failure(repo_dir: Path, mode: str, monkeypatch: pytest.MonkeyPatch) -> list[ReviewerResult]:
    real_remove = review_ensemble._remove_scratch

    def fake_remove(root: str, rel: str) -> None:
        if mode == "earlier_run" and rel.endswith("iter-1"):
            raise OSError("stale scratch locked")
        report_file = Path(root) / rel / "report.md"
        if mode == "earlier_reviewer_cleanup" and rel.endswith("reviewer-1") and report_file.exists():
            raise OSError("cannot delete reviewer-1 scratch")
        if mode == "lingering_report" and rel.endswith("reviewer-1") and report_file.exists():
            return
        real_remove(root, rel)

    monkeypatch.setattr(review_ensemble, "_remove_scratch", fake_remove)
    request = ReviewRequest(str(repo_dir), "head-sha", "main", "Title", "Body", "diff --git a/x b/x\n", 1)
    return run_ensemble(
        request,
        agent="fake-agent",
        model="fake-model",
        size=2,
        concurrency=1,
        **_serial_seams(),
    )


@pytest.mark.parametrize(
    ("mode", "expected_prefix"),
    [
        ("earlier_run", EARLIER_RUN_ISOLATION_PREFIX),
        ("earlier_reviewer_cleanup", EARLIER_REVIEWERS_ISOLATION_PREFIX),
        ("lingering_report", EARLIER_REVIEWERS_ISOLATION_PREFIX),
    ],
)
def test_serial_isolation_failure_uses_shared_prefix_and_is_recognised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, expected_prefix: str
) -> None:
    results = _drive_serial_isolation_failure(tmp_path, mode, monkeypatch)
    failed = [result for result in results if result.status is ReviewerStatus.FAILED]
    assert failed
    for result in failed:
        reason = result.failure_reason or ""
        assert reason.startswith(f"{expected_prefix}: ")
        assert any(reason.startswith(f"{prefix}: ") for prefix in ISOLATION_FAILURE_PREFIXES)
        assert is_isolation_failure_reason(reason) is True
        assert _failed_isolation(result) is True


@pytest.mark.parametrize("mode", ["earlier_run", "earlier_reviewer_cleanup", "lingering_report"])
def test_serial_isolation_failure_round_is_not_counted_and_is_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    serial_results = _drive_serial_isolation_failure(tmp_path / "ensemble", mode, monkeypatch)
    _fixed_reviewed_head(monkeypatch, "serial-isolation-head")
    ctx = _ensemble_ctx(tmp_path)
    failed_round = FakeEnsemble(serial_results)
    resumed_round = FakeEnsemble()

    with _LoopStubs():
        with monkeypatch.context() as isolation_round:
            isolation_round.setattr(local_tests, "run_measurement", _forbid)
            isolation_round.setattr(loop_iteration, "inspect_ci", _forbid)
            res = run_review_loop(
                ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=2, run_ensemble_fn=failed_round
            )
        recorded_before_resume = _review_iterations(tmp_path)
        restored = load_checkpoint(save_checkpoint(ctx, str(tmp_path / "checkpoint.json"))).context
        resumed = run_review_loop(
            restored, target=EXEC_TARGET, max_iterations=2, ensemble_size=2, run_ensemble_fn=resumed_round
        )

    assert len(failed_round.calls) == 1
    assert res["total_iterations"] == 0
    assert res["consensus"]["passes"] == 0
    assert res["consensus"]["status"] == "failed"
    assert "could not be isolated" in res["error"]
    assert "isolated copy" not in res["error"].lower()
    assert "copy" not in res["error"].lower()
    assert "not counted" in res["error"]
    assert "resumable" in res["error"]
    assert "review_stall_stop" not in ctx.review_state
    assert recorded_before_resume == set()
    assert [call["request"].iteration for call in resumed_round.calls] == [1]
    assert resumed["total_iterations"] == 1
    assert _review_iterations(tmp_path) == {1}


@pytest.mark.parametrize(
    "reason",
    [
        "runner exited with code 1",
        "runner failed while checking isolation: exit 1",
        f"unexpected error: {EARLIER_REVIEWERS_ISOLATION_PREFIX}: detail",
    ],
)
def test_non_isolation_failure_mentioning_isolation_is_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    _fixed_reviewed_head(monkeypatch, "other-failure-head")
    ctx = _ensemble_ctx(tmp_path)
    reviewers = [clean_reviewer(1), *failed_reviewers(2, reason=reason)]
    assert is_isolation_failure_reason(reason) is False
    assert _failed_isolation(reviewers[1]) is False

    with _LoopStubs():
        res = run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=1, ensemble_size=2, run_ensemble_fn=FakeEnsemble(reviewers)
        )
    assert res["total_iterations"] == 1
    assert res["ensemble_verdict"] == "FAILED"
    assert res.get("error") is None


def test_completed_reviewer_mentioning_isolation_in_report_is_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_reviewed_head(monkeypatch, "report-mentions-isolation-head")
    ctx = _ensemble_ctx(tmp_path)
    report_text = f"# Review\n\n{EARLIER_REVIEWERS_ISOLATION_PREFIX}: quoted in review notes.\n"
    completed = ReviewerResult.completed(
        1, "fake-agent", "fake-model", reviewer_report_rel(1, 1), report_text, CLEAN_TRAILER
    )
    assert _failed_isolation(completed) is False

    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=2,
            run_ensemble_fn=FakeEnsemble([completed, clean_reviewer(2)]),
        )
    assert res["total_iterations"] == 1
    assert res["consensus"]["passes"] == 1
    assert res.get("error") is None
    assert _review_iterations(tmp_path) == {1}
