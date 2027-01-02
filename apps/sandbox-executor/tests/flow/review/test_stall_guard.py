from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import review_ensemble
from sandbox_executor.budgets_timer import BudgetBreach
from sandbox_executor.flow import FlowContext, load_checkpoint, run_review_loop, save_checkpoint
from sandbox_executor.flow.review import local_tests, loop_iteration
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.stall_guard import (
    _ISOLATION_FAILURE_PREFIX,
    _ensemble_failure_summary,
    _every_reviewer_stalled,
    _handle_all_stall_round,
    _stall_failure_message,
    _stall_retry_refusal,
)
from sandbox_executor.flow.stages.review import _halted_review_message
from sandbox_executor.git_object_retry import RetriedOutcome
from sandbox_executor.git_repository import GitCommandError, UnreadableObjectGitError
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.review_ensemble_types import MAX_REASON_CHARS
from sandbox_executor.review_failure import OnceSleeper
from sandbox_executor.review_request import ReviewRequest
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.review_fakes import FakeEnsemble, clean_reviewer, failed_reviewers
from tests.review_flow_repo import LEDGER, append_row, flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

STALL_SECONDS = "75"
RAISED_SECONDS = "120"


def _stall_reason(budget_seconds: float = 75.0) -> str:
    return f"review turn cut short: {BudgetBreach('review', 'stall', budget_seconds, budget_seconds).describe()}"


def _run_stalled_loop(context: Any, **loop_options: Any) -> tuple[FakeEnsemble, dict[str, Any]]:
    ensemble = FakeEnsemble(failed_reviewers(1, 2, 3, reason=_stall_reason()))
    result = run_review_loop(
        context, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=ensemble, **loop_options
    )
    return ensemble, result


def _forbid(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("the forbidden seam was reached")


def _fixed_reviewed_head(monkeypatch: pytest.MonkeyPatch, head_sha: str) -> None:
    monkeypatch.setattr(
        loop_iteration,
        "_resolve_reviewed_target",
        lambda *_args, **_kwargs: (ReviewTarget(EXEC_TARGET, EXEC_TARGET, head_sha), None),
    )


def _refusal_state(head_sha: str, recorded_budget: float, message: str) -> tuple[Any, Any]:
    context = FlowContext(repo_dir="/nonexistent", execution_branch=EXEC_TARGET, token_reduce=False)
    context.review_state["review_stall_stop"] = {
        "head_sha": head_sha,
        "stall_budget_seconds": recorded_budget,
        "message": message,
    }
    state = _ReviewLoopState.create(1, 2, False, review_target=EXEC_TARGET)
    state.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, head_sha)
    return context, state


def test_every_reviewer_stalled_requires_all_nonempty_and_stall_cut():
    assert _every_reviewer_stalled([]) is False
    assert _every_reviewer_stalled([clean_reviewer(1), clean_reviewer(2)]) is False
    assert _every_reviewer_stalled([*failed_reviewers(1, reason=_stall_reason()), clean_reviewer(2)]) is False
    assert _every_reviewer_stalled(failed_reviewers(1, 2, reason=_stall_reason())) is True
    assert _every_reviewer_stalled(failed_reviewers(1, 2)) is False


def test_stall_failure_message_names_the_budget_and_the_env_var():
    message = _stall_failure_message(75.0, 3)
    assert "all 3 reviewers" in message
    assert "75 s turn stall budget" in message
    assert "HOLON_TURN_STALL_SECONDS" in message


def test_stall_retry_refusal_tracks_head_and_budget(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    message = _stall_failure_message(75.0, 3)
    context, state = _refusal_state("stalled-head", 75.0, message)
    refusal = _stall_retry_refusal(context, "/nonexistent", state)
    assert refusal is not None
    assert refusal["error"] == message
    assert refusal["consensus"]["status"] == "failed"
    assert refusal["total_iterations"] == 0

    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", RAISED_SECONDS)
    assert _stall_retry_refusal(context, "/nonexistent", state) is None

    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    moved = _ReviewLoopState.create(1, 2, False, review_target=EXEC_TARGET)
    moved.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, "new-code-head")
    assert _stall_retry_refusal(context, "/nonexistent", moved) is None


def test_stall_retry_refusal_accepts_bookkeeping_only_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "src/app.py")
    _git(tmp_path, "commit", "-q", "-m", "code")
    code_head = _git(tmp_path, "rev-parse", "HEAD").strip()
    append_row(tmp_path, {"execution_id": "E-stall-stop"})
    _git(tmp_path, "add", LEDGER)
    _git(tmp_path, "commit", "-q", "-m", "chore(review): record review ledger rows")
    ledger_head = _git(tmp_path, "rev-parse", "HEAD").strip()

    message = _stall_failure_message(75.0, 3)
    context, _state = _refusal_state(code_head, 75.0, message)
    moved = _ReviewLoopState.create(1, 2, False, review_target=EXEC_TARGET)
    moved.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, ledger_head)
    refusal = _stall_retry_refusal(context, str(tmp_path), moved)
    assert refusal is not None
    assert refusal["error"] == message


def test_ensemble_failure_summary_falls_back_to_the_old_text(tmp_path: Path):
    context = _ensemble_ctx(tmp_path)
    summaries = "reviewer 1 failed"
    assert _ensemble_failure_summary(context, summaries) == f"the reviewer ensemble did not complete ({summaries})"
    context.review_state["review_stall_stop"] = {"message": "stall message"}
    assert _ensemble_failure_summary(context, summaries) == "stall message"


def test_all_stalled_round_is_not_counted_as_a_review_iteration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    monkeypatch.setattr(local_tests, "run_measurement", _forbid)
    monkeypatch.setattr(loop_iteration, "inspect_ci", _forbid)
    _fixed_reviewed_head(monkeypatch, "stalled-head")
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        ensemble, res = _run_stalled_loop(ctx)
    assert ensemble.calls
    assert res["total_iterations"] == 0
    assert res["consensus"]["passes"] == 0
    assert res["consensus"]["status"] == "failed"
    assert "75 s turn stall budget" in res["error"]
    assert "HOLON_TURN_STALL_SECONDS" in res["error"]
    assert not [row for row in read_merged_rows(str(tmp_path / LEDGER)) if row.get("review_iteration")]
    stop = ctx.review_state["review_stall_stop"]
    assert stop["head_sha"] == "stalled-head"
    assert stop["stall_budget_seconds"] == 75.0
    assert "HOLON_TURN_STALL_SECONDS" in stop["message"]


def test_identical_head_and_budget_retry_is_refused_across_a_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _fixed_reviewed_head(monkeypatch, "stalled-head")
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        _run_stalled_loop(ctx)
        checkpoint_path = save_checkpoint(ctx, str(tmp_path / "checkpoint.json"))
        restored = load_checkpoint(checkpoint_path).context
        retry_ensemble, res = _run_stalled_loop(restored, run_resolver_fn=_forbid)
    assert retry_ensemble.calls == []
    assert res["consensus"]["approved"] is False
    assert res["consensus"]["status"] == "failed"
    assert res["consensus"]["passes"] == 0
    assert res["total_iterations"] == 0
    assert res["reviewers"] == []
    assert "75 s turn stall budget" in res["error"]
    assert "HOLON_TURN_STALL_SECONDS" in res["error"]


def test_bookkeeping_only_ledger_commit_still_refuses_the_retry(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _origin, work = flow_worktree_copy(tmp_path_factory, tmp_path / "repo")
    code_head = _git(work, "rev-parse", "HEAD").strip()
    _fixed_reviewed_head(monkeypatch, code_head)
    ctx = _ensemble_ctx(work)
    with _LoopStubs():
        _run_stalled_loop(ctx)
        assert ctx.review_state["review_stall_stop"]["head_sha"] == code_head
        append_row(work, {"execution_id": "E-stall-stop"})
        _git(work, "add", LEDGER)
        _git(work, "commit", "-q", "-m", "chore(review): record review ledger rows")
        ledger_head = _git(work, "rev-parse", "HEAD").strip()
        _fixed_reviewed_head(monkeypatch, ledger_head)
        retry_ensemble, res = _run_stalled_loop(ctx)
    assert retry_ensemble.calls == []
    assert res["consensus"]["status"] == "failed"
    assert "HOLON_TURN_STALL_SECONDS" in res["error"]


def test_raised_stall_budget_allows_the_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _origin, work = flow_worktree_copy(tmp_path_factory, tmp_path / "repo")
    _fixed_reviewed_head(monkeypatch, _git(work, "rev-parse", "HEAD").strip())
    ctx = _ensemble_ctx(work)
    with _LoopStubs():
        _run_stalled_loop(ctx)
        assert ctx.review_state["review_stall_stop"]["stall_budget_seconds"] == 75.0
        monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", RAISED_SECONDS)
        retry_ensemble, res = _run_stalled_loop(ctx)
    assert retry_ensemble.calls
    assert "120 s turn stall budget" in res["error"]
    assert ctx.review_state["review_stall_stop"]["stall_budget_seconds"] == 120.0


def test_advanced_code_head_allows_the_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _fixed_reviewed_head(monkeypatch, "stalled-head")
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        _run_stalled_loop(ctx)
        _fixed_reviewed_head(monkeypatch, "advanced-head")
        retry_ensemble, res = _run_stalled_loop(ctx)
    assert retry_ensemble.calls
    assert ctx.review_state["review_stall_stop"]["head_sha"] == "advanced-head"
    assert res["total_iterations"] == 0


def test_a_non_all_stalled_round_clears_the_recorded_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _fixed_reviewed_head(monkeypatch, "stalled-head")
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        _run_stalled_loop(ctx)
        assert "review_stall_stop" in ctx.review_state
        monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", RAISED_SECONDS)
        run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=FakeEnsemble())
        assert "review_stall_stop" not in ctx.review_state
        monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
        _, res = _run_stalled_loop(ctx)
    assert "HOLON_TURN_STALL_SECONDS" not in str(res.get("error") or "")
    assert res["consensus"]["status"] != "failed"


def test_partial_stall_keeps_iteration_counting_and_error_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _fixed_reviewed_head(monkeypatch, "stalled-head")
    ctx = _ensemble_ctx(tmp_path)
    reviewers = [*failed_reviewers(1, 2, reason=_stall_reason()), clean_reviewer(3)]
    with _LoopStubs():
        res = run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=1, ensemble_size=3, run_ensemble_fn=FakeEnsemble(reviewers)
        )
    assert res["total_iterations"] == 1
    assert res.get("error") is None
    assert "review_stall_stop" not in ctx.review_state


def test_quota_stopped_ensemble_keeps_its_existing_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    quota_reason = "the reviewer exited with code 1 (quota: You've hit your monthly spend limit.)"
    monkeypatch.setattr(local_tests, "run_measurement", _forbid)
    _fixed_reviewed_head(monkeypatch, "quota-head")
    ctx = _ensemble_ctx(tmp_path)
    reviewers = failed_reviewers(1, 2, 3, reason=quota_reason)
    with _LoopStubs():
        res = run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=1, ensemble_size=3, run_ensemble_fn=FakeEnsemble(reviewers)
        )
    assert res["total_iterations"] == 1
    assert res["ensemble_verdict"] == "FAILED"
    assert res.get("error") is None
    assert "review_stall_stop" not in ctx.review_state


def test_halted_review_message_falls_back_to_the_recorded_stall_message(tmp_path: Path):
    ctx = _ensemble_ctx(tmp_path)
    loop_res = {"ensemble_verdict": "FAILED"}
    summaries = "reviewer 1 failed"
    ctx.review_state["review_stall_stop"] = {
        "head_sha": "stalled-head",
        "stall_budget_seconds": 75.0,
        "message": _stall_failure_message(75.0, 3),
    }
    stalled_message = _halted_review_message(ctx, loop_res, None, {}, summaries)
    assert stalled_message is not None
    assert "75 s turn stall budget" in stalled_message
    assert "HOLON_TURN_STALL_SECONDS" in stalled_message
    del ctx.review_state["review_stall_stop"]
    plain_message = _halted_review_message(ctx, loop_res, None, {}, summaries)
    assert plain_message == f"Autonomous review failed: the reviewer ensemble did not complete ({summaries})."


ISOLATION_REASON = (
    f"{_ISOLATION_FAILURE_PREFIX}: "
    "git could not read object 1234567890abcdef1234567890abcdef12345678 after 4 attempts; "
    "the flow is resumable once the object is readable\n"
    "Git command failed with exit code 128: git clone\n"
    "error: unable to open loose object 1234567890abcdef1234567890abcdef12345678: Permission denied"
)


def _review_iterations(repo_dir: Path) -> set[Any]:
    rows = read_merged_rows(str(repo_dir / LEDGER))
    return {row["review_iteration"] for row in rows if row.get("review_iteration")}


def _isolation_round_reviewers() -> list[Any]:
    return [clean_reviewer(1), *failed_reviewers(2, reason=ISOLATION_REASON), clean_reviewer(3)]


def _stub_round(reviewers: list[Any], counted_passes: int = 1) -> tuple[Any, _ReviewLoopState]:
    logged: list[str] = []
    rt = SimpleNamespace(
        counted_passes=counted_passes, context=SimpleNamespace(review_state={}, log=logged.append, logged=logged)
    )
    state = _ReviewLoopState.create(1, 2, False, review_target=EXEC_TARGET)
    state.iteration = 3
    state.reviewers = reviewers
    return rt, state


def test_failed_isolation_round_takes_back_the_iteration_and_the_counted_pass():
    rt, state = _stub_round(_isolation_round_reviewers())
    assert _handle_all_stall_round(rt, state) is True
    assert state.iteration == 2
    assert rt.counted_passes == 0
    assert state.infra_error is not None
    assert "1 of 3 reviewers could not get an isolated copy" in state.infra_error
    assert "resumable" in state.infra_error
    assert "1234567890abcdef1234567890abcdef12345678" in state.infra_error
    assert "review_stall_stop" not in rt.context.review_state
    assert rt.context.logged == [f"[Review Loop] {state.infra_error}"]


def test_round_without_isolation_failure_keeps_its_counters():
    rt, state = _stub_round([clean_reviewer(1), *failed_reviewers(2)])
    assert _handle_all_stall_round(rt, state) is False
    assert state.iteration == 3
    assert rt.counted_passes == 1
    assert state.infra_error is None


def test_reused_approved_reviewers_never_count_as_failed_isolation():
    rt, state = _stub_round([clean_reviewer(1), clean_reviewer(2)], counted_passes=0)
    assert _handle_all_stall_round(rt, state) is False
    assert rt.counted_passes == 0


def test_isolation_prefix_matches_the_reason_the_ensemble_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    @contextmanager
    def unisolatable(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("clone failed")
        yield

    monkeypatch.setattr(review_ensemble, "isolated_reviewer", unisolatable)
    monkeypatch.setattr(review_ensemble, "_record", lambda _request, results, result: results.append(result))
    request = ReviewRequest(str(tmp_path), "head", "main", "title", "body", "diff", 1)
    slots = review_ensemble._ReviewerSlots(request, "fake-agent", "fake-model", {}, OnceSleeper(lambda _s: None))
    results: list[Any] = []
    review_ensemble._record_isolated_reviewer(slots, str(tmp_path), results, 1)
    assert results[0].failure_reason.startswith(f"{_ISOLATION_FAILURE_PREFIX}: ")


def test_a_long_isolation_failure_keeps_the_object_and_resumable_within_the_reason_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    object_id = "1234567890abcdef1234567890abcdef12345678"
    long_output = "warning: unrelated clone progress line\n" * 40
    error = GitCommandError(
        128, "clone --shared src dst", f"{long_output}error: unable to open loose object {object_id}: Permission denied"
    )

    @contextmanager
    def unisolatable(*_args: Any, **_kwargs: Any) -> Any:
        raise UnreadableObjectGitError(error, RetriedOutcome(None, object_id, 4))
        yield

    monkeypatch.setattr(review_ensemble, "isolated_reviewer", unisolatable)
    monkeypatch.setattr(review_ensemble, "_record", lambda _request, results, result: results.append(result))
    request = ReviewRequest(str(tmp_path), "head", "main", "title", "body", "diff", 1)
    slots = review_ensemble._ReviewerSlots(request, "fake-agent", "fake-model", {}, OnceSleeper(lambda _s: None))
    results: list[Any] = []
    review_ensemble._record_isolated_reviewer(slots, str(tmp_path), results, 1)
    cut_reason = results[0].failure_reason[:MAX_REASON_CHARS]
    assert object_id in cut_reason
    assert "resumable" in cut_reason


def test_failed_isolation_round_is_not_counted_across_a_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _fixed_reviewed_head(monkeypatch, "isolation-head")
    ctx = _ensemble_ctx(tmp_path)
    failed_round = FakeEnsemble(_isolation_round_reviewers())
    resumed_round = FakeEnsemble()
    with _LoopStubs():
        with monkeypatch.context() as isolation_round:
            isolation_round.setattr(local_tests, "run_measurement", _forbid)
            isolation_round.setattr(loop_iteration, "inspect_ci", _forbid)
            res = run_review_loop(
                ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=failed_round
            )
        recorded_before_resume = _review_iterations(tmp_path)
        restored = load_checkpoint(save_checkpoint(ctx, str(tmp_path / "checkpoint.json"))).context
        resumed = run_review_loop(
            restored, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=resumed_round
        )
    assert len(failed_round.calls) == 1
    assert res["total_iterations"] == 0
    assert res["consensus"]["passes"] == 0
    assert res["consensus"]["status"] == "failed"
    assert "could not get an isolated copy" in res["error"]
    assert "resumable" in res["error"]
    assert "review_stall_stop" not in ctx.review_state
    assert [call["request"].iteration for call in resumed_round.calls] == [1]
    assert resumed["total_iterations"] == 1
    assert recorded_before_resume == set()
    assert _review_iterations(tmp_path) == {1}


def test_copy_timeout_after_retries_reports_attempts_and_is_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    @contextmanager
    def timed_out_copy(*_args: Any, **_kwargs: Any) -> Any:
        raise TimeoutError("copy timed out after 3 attempts: Git command timed out after 300s: git fetch")
        yield

    monkeypatch.setattr(review_ensemble, "isolated_reviewer", timed_out_copy)
    monkeypatch.setattr(review_ensemble, "_record", lambda _request, results, result: results.append(result))
    request = ReviewRequest(str(tmp_path), "head", "main", "title", "body", "diff", 1)
    slots = review_ensemble._ReviewerSlots(request, "fake-agent", "fake-model", {}, OnceSleeper(lambda _s: None))
    results: list[Any] = []
    for index in (1, 2, 3):
        review_ensemble._record_isolated_reviewer(slots, str(tmp_path), results, index)

    rt, state = _stub_round(results)
    assert _handle_all_stall_round(rt, state) is True
    assert state.iteration == 2
    assert rt.counted_passes == 0
    assert state.infra_error is not None
    assert (
        "3 of 3 reviewers could not get an isolated copy, so this round is not counted and the flow is resumable:"
        in state.infra_error
    )
    assert "copy timed out after 3 attempts" in state.infra_error
