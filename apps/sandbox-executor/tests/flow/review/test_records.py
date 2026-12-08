"""Tests that the Stage 4 review loop appends validated, byte-compatible ACT-* rows to the ledger."""

import json
import os
import shutil
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, run_review_loop, run_review_stage
from sandbox_executor.flow.review.records import _reviewer_summary, record_review_action, reviewer_from_summary
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ledger.fragments import iter_fragment_files
from sandbox_executor.review_ensemble import (
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewFinding,
)
from sandbox_executor.review_report import with_reviewer_detail

from tests.flow.github.fake_github import FakeGitHub, merge_view
from tests.flow.helpers import (
    EXECUTION_ID_PATTERNS,
    HISTORICAL_KEYS_BY_PREFIX,
    HISTORICAL_RESOLVER_KEYS,
    HISTORICAL_REVIEW_KEYS,
    REAL_EXECUTIONS_LEDGER,
    REVIEWER_ROW_KEYS,
    _git,
    _ledger_fingerprint,
    _prefix,
    _verified_diff,
)
from tests.review_flow_repo import LEDGER, added_rows, build_flow_worktree, changed_paths
from tests.review_loop_stubs import EXEC_TARGET


def _read_rows(ledger: Path) -> list[dict]:
    return read_merged_rows(str(ledger))


def _ledger_text(ledger: Path) -> str:
    """The raw text of the canonical ledger and every pending fragment the loop appended to."""
    paths = [str(ledger)] if ledger.exists() else []
    return "".join(Path(path).read_text(encoding="utf-8") for path in [*paths, *iter_fragment_files(str(ledger))])


class TestStage4LedgerProvenance:
    """Stage 4 review loop must append validated, byte-compatible ACT-* rows to executions.jsonl."""

    @pytest.fixture(autouse=True)
    def _guard_real_ledger(self):
        """Fail if any test touches the repository's own canonical execution ledger."""
        before = _ledger_fingerprint(REAL_EXECUTIONS_LEDGER)
        yield
        assert _ledger_fingerprint(REAL_EXECUTIONS_LEDGER) == before, "Real executions.jsonl was modified"

    def _run_dirty_then_clean_loop(
        self, tmp_path, monkeypatch, posting_side_effect=None, review_results=(), comment_result=None
    ):
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            dry_run=False,
        )
        # The local-tests fallback only passes on a recorded Stage 3 test result.
        ctx.stage_results["execute"] = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.SUCCESS,
            payload={"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0},
        )
        github = FakeGitHub(
            views=[merge_view("CONFLICTING", "DIRTY"), merge_view()],
            review_results=list(review_results),
            **({"comment_result": comment_result} if comment_result else {}),
        )
        # A raising poster is unreachable through the adapter (the posting ladder catches every gh failure), so that
        # case raises from the report builder inside post_pr_review_consensus: a documented non-loop seam.
        with monkeypatch.context() as mp, _verified_diff():
            mp.setattr(shutil, "which", lambda *_, **__: None)
            if posting_side_effect is not None:

                def fail_report(*args, **kwargs):
                    if isinstance(posting_side_effect, BaseException):
                        raise posting_side_effect
                    return posting_side_effect(*args, **kwargs)

                mp.setattr(
                    "sandbox_executor.flow.github.review_post.build_pr_review_consensus_report",
                    fail_report,
                )
            result = run_review_loop(ctx, auto_pr=False, max_iterations=1, github=github)
        return ctx, result, tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"

    def test_review_loop_appends_act_rows_to_target_repository(self, tmp_path, monkeypatch):
        _, result, ledger = self._run_dirty_then_clean_loop(tmp_path, monkeypatch)

        # The dirty first iteration stops the loop (no resolver); the review of it is still posted.
        assert result["consensus"]["approved"] is False
        action_rows = [r for r in _read_rows(ledger) if _prefix(r) in HISTORICAL_KEYS_BY_PREFIX]
        assert [_prefix(r) for r in action_rows] == ["ACT-REV", "ACT-REV", "ACT-REV", "ACT-REV", "ACT-FIND", "ACT-POST"]
        for row in action_rows:
            assert row["entry_type"] == "action"
            assert row["action_origin"] == "pr_review"
        timestamps = [r["created_at"] for r in action_rows]
        assert timestamps == sorted(timestamps)
        assert action_rows[-1]["outcome"] == "success"

        ledger_dir = ledger.parent
        assert sorted(p.name for p in ledger_dir.iterdir() if p.suffix == ".jsonl") == []
        assert sorted(p.name for p in (ledger_dir / "pending").iterdir()) == ["executions"]
        assert not (ledger_dir / "actions.jsonl").exists()
        assert not (ledger_dir / "reviews.jsonl").exists()

    def test_review_rows_are_byte_compatible_with_historical_shapes(self, tmp_path, monkeypatch):
        import re

        _, _, ledger = self._run_dirty_then_clean_loop(tmp_path, monkeypatch)

        raw_lines = [line for line in _ledger_text(ledger).splitlines() if line.strip()]
        seen: set[str] = set()
        for raw in raw_lines:
            row = json.loads(raw)
            prefix = _prefix(row)
            if prefix not in HISTORICAL_KEYS_BY_PREFIX:
                continue
            seen.add(prefix)
            expected = HISTORICAL_KEYS_BY_PREFIX[prefix]
            if "review_reviewer_index" in row:
                # Per-reviewer rows keep the historical keys and add only the documented reviewer keys.
                expected = [*HISTORICAL_REVIEW_KEYS[:-1], *REVIEWER_ROW_KEYS, "created_at"]
            assert list(row.keys()) == expected, prefix
            assert re.match(EXECUTION_ID_PATTERNS[prefix], row["execution_id"]), row["execution_id"]
            # Serialised exactly as json.dumps would have written the literal.
            assert raw == json.dumps(row)
        # New runs never write the per-iteration resolver row; historical ACT-RES rows stay valid.
        assert seen == set(HISTORICAL_KEYS_BY_PREFIX) - {"ACT-RES"}

    def test_act_post_recorded_when_posting_raises(self, tmp_path, caplog, monkeypatch):
        caplog.set_level("WARNING", logger="sandbox_executor.flow")
        ctx, result, ledger = self._run_dirty_then_clean_loop(
            tmp_path, monkeypatch, posting_side_effect=RuntimeError("gh exploded")
        )

        post_rows = [r for r in _read_rows(ledger) if _prefix(r) == "ACT-POST"]
        assert len(post_rows) == 1
        assert post_rows[0]["outcome"] == "failure"
        assert post_rows[0]["error_context"] == "gh exploded"
        assert "dual-posted" not in post_rows[0]["action"]
        assert "posting to GitHub failed" in post_rows[0]["action"]
        assert list(post_rows[0].keys()) == [*HISTORICAL_RESOLVER_KEYS[:-1], "error_context", "created_at"]
        assert result["posting"] == {"error": "gh exploded"}
        assert any("gh exploded" in rec.getMessage() for rec in caplog.records if rec.levelname == "WARNING")
        assert any("gh exploded" in line for line in ctx.logs)

    def test_act_post_redacts_credentials_when_posting_raises(self, tmp_path, caplog, monkeypatch):
        caplog.set_level("WARNING", logger="sandbox_executor.flow")
        sample_value = "ghp_" + "Q" * 36
        ctx, result, ledger = self._run_dirty_then_clean_loop(
            tmp_path, monkeypatch, posting_side_effect=RuntimeError(f"gh exploded using {sample_value}")
        )

        post_rows = [r for r in _read_rows(ledger) if _prefix(r) == "ACT-POST"]
        assert len(post_rows) == 1
        assert post_rows[0]["error_context"] == "gh exploded using *******"
        assert sample_value not in _ledger_text(ledger)
        assert sample_value not in str(result["posting"])
        assert all(sample_value not in rec.getMessage() for rec in caplog.records)
        assert all(sample_value not in line for line in ctx.logs)

    def test_act_post_records_returned_failure_diagnostics(self, tmp_path, monkeypatch):
        sample_value = "ghp_" + "Z" * 36
        _, _, ledger = self._run_dirty_then_clean_loop(
            tmp_path,
            monkeypatch,
            review_results=[(1, "", f"bad credentials {sample_value}")],
            comment_result=(1, "", "rejected"),
        )

        post_rows = [r for r in _read_rows(ledger) if _prefix(r) == "ACT-POST"]
        assert len(post_rows) == 1
        error_context = post_rows[0]["error_context"]
        assert post_rows[0]["outcome"] == "failure"
        assert "Review posting failed: review=False, comment=False." in error_context
        assert "official_review: Official review submission failed (exit code 1)" in error_context
        assert "*******" in error_context
        assert "discussion_comment: gh pr comment failed (exit code 1): rejected" in error_context
        assert sample_value not in _ledger_text(ledger)

    def test_act_post_error_context_redacts_before_truncating(self, tmp_path, monkeypatch):
        from sandbox_executor.flow import POSTING_ERROR_CONTEXT_MAX_CHARS

        sample_value = "ghp_" + "K" * 36
        padding = "x" * (POSTING_ERROR_CONTEXT_MAX_CHARS - 40)
        _, _, ledger = self._run_dirty_then_clean_loop(
            tmp_path,
            monkeypatch,
            review_results=[(1, "", f"{padding} {sample_value} trailing detail")],
            comment_result=(1, "", ""),
        )

        error_context = next(r for r in _read_rows(ledger) if _prefix(r) == "ACT-POST")["error_context"]
        assert len(error_context) <= POSTING_ERROR_CONTEXT_MAX_CHARS
        assert "ghp_" not in error_context
        assert "ghp_" not in _ledger_text(ledger)

    def test_dry_run_suppresses_appends_visibly(self, tmp_path, monkeypatch):
        ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1/P-2/E-3/_", dry_run=True)
        monkeypatch.setattr(shutil, "which", lambda *_, **__: None)
        run_review_loop(ctx, auto_pr=False, max_iterations=1, github=FakeGitHub(standing_view=merge_view()))

        assert not (tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl").exists()
        assert any("Dry run" in line and "ledger record(s) not appended" in line for line in ctx.logs)

    def test_unwritable_ledger_warns_and_does_not_raise(self, tmp_path, caplog, monkeypatch):
        caplog.set_level("WARNING")
        ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1/P-2/E-3/_", dry_run=False)
        ctx.stage_results["execute"] = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.SUCCESS,
            payload={"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0},
        )
        ledger_path = str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl")
        github = FakeGitHub(standing_view=merge_view())

        def deny_lock(_self):
            raise PermissionError("ledger denied")

        def deny_append(*_args, **_kwargs):
            raise PermissionError("denied")

        monkeypatch.setattr(shutil, "which", lambda *_, **__: None)
        monkeypatch.setattr("sandbox_executor.ledger.LedgerLock.__enter__", deny_lock)
        monkeypatch.setattr("sandbox_executor.knowledge.records.atomic_ledger_append", deny_append)
        with _verified_diff():
            result = run_review_loop(ctx, auto_pr=False, max_iterations=1, github=github)

        assert result["consensus"]["approved"] is True
        warnings = [rec.getMessage() for rec in caplog.records if rec.levelname == "WARNING"]
        assert any(ledger_path in msg and "ledger denied" in msg and "ACT-REV" in msg for msg in warnings)
        assert any(ledger_path in msg and "ACT-POST" in msg for msg in warnings)
        assert any("review summary" in msg for msg in warnings)
        assert any(ledger_path in line and "ledger denied" in line for line in ctx.logs)
        ledger_dir = tmp_path / "holon-knowledge" / "ledger"
        assert not ledger_dir.exists() or not any(ledger_dir.iterdir())

    @pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file permissions")
    def test_read_only_ledger_directory_warns_and_does_not_raise(self, tmp_path, caplog, monkeypatch):
        caplog.set_level("WARNING")
        ledger_dir = tmp_path / "holon-knowledge" / "ledger"
        ledger_dir.mkdir(parents=True)
        ledger_dir.chmod(0o555)
        ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1/P-2/E-3/_", dry_run=False)
        monkeypatch.setattr(shutil, "which", lambda *_, **__: None)
        try:
            run_review_loop(ctx, auto_pr=False, max_iterations=1, github=FakeGitHub(standing_view=merge_view()))
        finally:
            ledger_dir.chmod(0o755)

        warnings = [rec.getMessage() for rec in caplog.records if rec.levelname == "WARNING"]
        assert any(str(ledger_dir / "executions.jsonl") in msg for msg in warnings)
        assert list(ledger_dir.iterdir()) == []

    def test_record_review_action_rejects_invalid_record_without_writing(self, tmp_path, caplog):
        from sandbox_executor.flow import record_review_action

        caplog.set_level("WARNING")
        ctx = FlowContext(repo_dir=str(tmp_path))
        ledger = tmp_path / "executions.jsonl"
        bad = {
            "action_id": "ACT-REV-1-deadbeef",
            "execution_id": "REV-ITR-1-1",
            "action": "x",
            "category": "not-a-category",
            "target": "t",
            "outcome": "success",
        }
        assert record_review_action(ctx, str(ledger), bad) is None
        assert not ledger.exists()
        assert any("not-a-category" in rec.getMessage() for rec in caplog.records if rec.levelname == "WARNING")


def test_a_stage_4_exit_by_raise_commits_the_rows_the_loop_recorded(tmp_path, monkeypatch):
    """The Stage 4 backstop: a loop that recorded a row and then raised leaves no ledger file modified."""
    origin, work = build_flow_worktree(tmp_path)
    ctx = FlowContext(repo_dir=str(work), execution_branch=EXEC_TARGET, token_reduce=False)
    exec_file = str(work / LEDGER)
    row = {
        "action_id": "ACT-REV-0123456789ab",
        "execution_id": "REV-ITR-1-1",
        "action": "recorded before the raise",
        "category": "code",
        "target": EXEC_TARGET,
        "outcome": "failure",
        "entry_type": "action",
    }

    def recording_then_raising(context, *, github=None):
        record_review_action(context, exec_file, row)
        raise RuntimeError("review loop crashed")

    monkeypatch.setattr("sandbox_executor.flow.stages.review._run_engine_review_loop", recording_then_raising)
    monkeypatch.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_, **__: None)
    with pytest.raises(RuntimeError, match="review loop crashed"):
        run_review_stage(ctx)

    assert _git(work, "status", "--porcelain") == ""
    assert changed_paths(work) == ["holon-knowledge/ledger/pending/executions/I-100-intent.jsonl"]
    assert [r["action"] for r in added_rows(work)] == ["recorded before the raise"]
    assert _git(origin, "rev-parse", f"refs/heads/{EXEC_TARGET}") == _git(work, "rev-parse", "HEAD")
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == EXEC_TARGET


def _valid_summary() -> dict:
    return {
        "index": 1,
        "agent": "codex",
        "model": "gpt-5",
        "status": "COMPLETED",
        "verdict": "APPROVED",
        "counts": {"critical": 0, "important": 0, "nit": 0},
        "findings": [],
        "failure_reason": None,
        "review_data": None,
    }


def test_reviewer_from_summary_round_trips_clean_approved_with_detail():
    base = ReviewerResult(
        index=1,
        agent="codex",
        model="gpt-5",
        status=ReviewerStatus.COMPLETED,
        verdict=ReviewerVerdict.APPROVED,
        counts=ReviewCounts(),
        findings=(),
        report_path="/tmp/r1.md",
    )
    reviewer = with_reviewer_detail(
        base,
        {
            "roles": [{"role": "correctness", "verdict": "PASS", "review": "solid"}],
            "verified": [{"claim": "tests pass", "evidence": "pytest"}],
            "findings": [],
        },
    )
    summary = _reviewer_summary(reviewer)
    restored = reviewer_from_summary(summary)
    assert restored is not None
    assert _reviewer_summary(restored) == summary


def test_reviewer_from_summary_round_trips_changes_requested_with_findings():
    reviewer = ReviewerResult(
        index=2,
        agent="claude",
        model="sonnet",
        status=ReviewerStatus.COMPLETED,
        verdict=ReviewerVerdict.CHANGES_REQUESTED,
        counts=ReviewCounts(critical=1, important=1, nit=0),
        findings=(
            ReviewFinding("critical", "src/a.py", 12, "null deref"),
            ReviewFinding("important", "src/b.py", None, "missing check"),
        ),
        report_path="",
    )
    summary = _reviewer_summary(reviewer)
    restored = reviewer_from_summary(summary)
    assert restored is not None
    assert _reviewer_summary(restored) == summary


def test_reviewer_from_summary_round_trips_failed_reviewer():
    reviewer = ReviewerResult(
        index=3,
        agent="gemini",
        model="pro",
        status=ReviewerStatus.FAILED,
        verdict=None,
        counts=ReviewCounts(),
        findings=(),
        report_path="",
        failure_reason="timed out",
    )
    summary = _reviewer_summary(reviewer)
    restored = reviewer_from_summary(summary)
    assert restored is not None
    assert _reviewer_summary(restored) == summary


@pytest.mark.parametrize(
    "bad_summary",
    [
        None,
        "not-a-mapping",
        ["list"],
        {k: v for k, v in _valid_summary().items() if k != "index"},
        {k: v for k, v in _valid_summary().items() if k != "counts"},
        {**_valid_summary(), "index": True},
        {**_valid_summary(), "index": "1"},
        {**_valid_summary(), "agent": 1},
        {**_valid_summary(), "model": None},
        {**_valid_summary(), "status": "BOGUS"},
        {**_valid_summary(), "verdict": "BOGUS"},
        {**_valid_summary(), "counts": "bad"},
        {**_valid_summary(), "counts": {"critical": True, "important": 0, "nit": 0}},
        {**_valid_summary(), "counts": {"critical": 0, "important": "0", "nit": 0}},
        {**_valid_summary(), "counts": {"critical": 0, "important": 0}},
        {**_valid_summary(), "findings": "not-a-list"},
        {**_valid_summary(), "findings": ["not-a-mapping"]},
        {**_valid_summary(), "findings": [{"severity": "nit", "file": "a.py", "line": True, "summary": "x"}]},
        {**_valid_summary(), "findings": [{"severity": 1, "file": "a.py", "line": 1, "summary": "x"}]},
        {**_valid_summary(), "findings": [{"severity": "nit", "file": "a.py"}]},
        {**_valid_summary(), "failure_reason": 123},
    ],
)
def test_reviewer_from_summary_rejects_malformed_inputs(bad_summary):
    assert reviewer_from_summary(bad_summary) is None
