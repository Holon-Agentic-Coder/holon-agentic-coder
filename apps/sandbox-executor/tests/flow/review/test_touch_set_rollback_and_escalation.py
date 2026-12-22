from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.git_refs import _read_ledger_rows
from sandbox_executor.flow.review import ledger_commit, loop_resolver_step, refused_head_rollback
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.rejected_attempt_record import _record_rejected_attempt
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.out_of_touch_set_evidence import OutOfTouchSetRequest
from sandbox_executor.review_paths import REJECTED_DIR
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.flow.review.test_loop_out_of_touch_set import PLAN_ROW, _seed_plan_rows
from tests.review_flow_repo import LEDGER, LEDGER_PREFIX, added_rows, flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx

OUT_OF_SCOPE_A = "docs/out_of_scope_a.md"
OUT_OF_SCOPE_B = "docs/out_of_scope_b.md"
ADDED_LINE_A = "refused resolver line a"
ADDED_LINE_B = "refused resolver line b"
FINDING = FindingRow(
    id="R1-F1",
    severity="important",
    path="src/app.py",
    line=1,
    reviewers=(1,),
    summary="needs test coverage",
    recommendation="add unit test in tests/test_app.py",
)
TEST_REQUEST = OutOfTouchSetRequest(
    paths=("tests/test_app.py",),
    finding_ids=(FINDING.id,),
    reasons=((FINDING.id, "requires out-of-touch-set edit: tests/test_app.py"),),
    rejected_tokens=(),
)


def _origin_head(work: Path) -> str:
    return _git(work, "ls-remote", "origin", f"refs/heads/{EXEC_TARGET}").split()[0]


def _plan_rows_on_origin(work: Path) -> list[dict[str, Any]]:
    _git(work, "fetch", "-q", "origin")
    return _read_ledger_rows(str(work), f"refs/remotes/origin/{EXEC_TARGET}", "plans.jsonl")


def _make_runtime(
    work: Path, intent_data: dict[str, Any], resolver_fn: Any
) -> tuple[_LoopRuntime, _ReviewLoopState, FlowContext]:
    ctx = _ensemble_ctx(work, intent_data=intent_data)
    head = _git(work, "rev-parse", "HEAD")
    rt = _LoopRuntime(
        context=ctx,
        repo_dir=str(work),
        review_target=EXEC_TARGET,
        target_branch="main",
        effective_dry_run=False,
        github=SimpleNamespace(),  # type: ignore[arg-type]
        proxy_env={},
        test_gate=SimpleNamespace(advance_ledger_head=lambda *_: None),  # type: ignore[arg-type]
        ci_seams=SimpleNamespace(),  # type: ignore[arg-type]
        recorder=SimpleNamespace(record=lambda *_: 0),  # type: ignore[arg-type]
        exec_file=str(work / LEDGER),
        run_ensemble_fn=None,
        run_resolver_fn=resolver_fn,
        ensemble_size=3,
        resolver_enabled=True,
        noise_rerun_enabled=False,
        iteration_budget_seconds=None,
        clock=lambda: 0.0,
        pr_text=("", ""),
        skip_post=True,
        auto_pr=False,
    )
    state = _ReviewLoopState.create(1, 2, False, review_target=EXEC_TARGET)
    state.iteration = 1
    state.resolved_target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=head)
    state.carried_rows = [FINDING]
    return rt, state, ctx


def test_touch_set_violation_rollback_records_rejected_paths_and_pushes_clean_ledger(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    reviewed = _git(work, "rev-parse", "HEAD")
    (work / "docs").mkdir()
    (work / OUT_OF_SCOPE_A).write_text(f"{ADDED_LINE_A}\n", encoding="utf-8")
    (work / OUT_OF_SCOPE_B).write_text(f"{ADDED_LINE_B}\n", encoding="utf-8")
    _git(work, "add", OUT_OF_SCOPE_A, OUT_OF_SCOPE_B)
    _git(work, "commit", "-q", "-m", "resolver: out of scope files")
    refused = _git(work, "rev-parse", "HEAD")

    refusal = f"touch_set_violation: {OUT_OF_SCOPE_A}, {OUT_OF_SCOPE_B}"
    monkeypatch.setattr(refused_head_rollback, "_resolver_touch_set_refusal", lambda *_: refusal)
    monkeypatch.setattr(refused_head_rollback, "_resolver_historical_plan_refusal", lambda *_: None)

    context = FlowContext(repo_dir=str(work), execution_branch=EXEC_TARGET)
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=reviewed)
    raw_outcome = ResolverOutcome(head_sha=refused, pushed=False, error=f"Resolver push failed: {refusal}")

    rolled_back = refused_head_rollback._roll_back_refused_resolver_head(context, target, 1, raw_outcome)

    expected_patch = os.path.join(REJECTED_DIR, f"iter-1-{refused[:12]}-out-of-scope.patch")
    assert rolled_back.rejected_patch == expected_patch
    patch_text = (work / expected_patch).read_text(encoding="utf-8")
    assert f"+{ADDED_LINE_A}" in patch_text and f"+{ADDED_LINE_B}" in patch_text
    assert _git(work, "rev-parse", "HEAD") == reviewed
    assert not (work / OUT_OF_SCOPE_A).exists() and not (work / OUT_OF_SCOPE_B).exists()

    _record_rejected_attempt(context, str(work / LEDGER), EXEC_TARGET, 1, rolled_back)
    commit = ledger_commit._commit_pending_ledger_rows(context, 1, "resolver failed")

    assert commit is not None and commit.pushed is True
    assert _git(origin, "rev-parse", f"refs/heads/{EXEC_TARGET}") == commit.sha
    assert _git(work, "rev-parse", f"{commit.sha}^") == reviewed
    assert all(
        path.startswith(LEDGER_PREFIX)
        for path in _git(work, "show", "--name-only", "--format=", commit.sha).splitlines()
    )

    rows = added_rows(work, commit.sha)
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "failure"
    assert row["rejected_patch"] == rolled_back.rejected_patch
    assert row["failed_tests"] == []
    assert "resolver change rejected: scope guard refused push" in row["action"]
    assert OUT_OF_SCOPE_A in row["error_context"] and OUT_OF_SCOPE_B in row["error_context"]
    assert f"patch saved at {expected_patch}" in row["error_context"]


def test_pre_push_test_failure_keeps_existing_rejected_attempt_row_format(tmp_path: Path) -> None:
    ledger = tmp_path / "executions.jsonl"
    context = FlowContext(repo_dir=str(tmp_path), execution_branch=EXEC_TARGET)
    outcome = ResolverOutcome(
        error="pre-push tests failed",
        rejected_patch=os.path.join(REJECTED_DIR, "iter-2.patch"),
        rejected_patch_text="diff --git a/src/app.py b/src/app.py\n+x = 2\n",
        failed_tests=("tests/test_app.py::test_fail",),
        test_summary="FAILED tests/test_app.py::test_fail - AssertionError",
    )

    _record_rejected_attempt(context, str(ledger), EXEC_TARGET, 2, outcome)

    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "Review Loop iteration 2 resolver change rejected: pre-push tests failed"
    assert row["outcome"] == "failure"
    assert row["failed_tests"] == ["tests/test_app.py::test_fail"]
    assert "FAILED tests/test_app.py::test_fail" in row["error_context"]
    assert row["rejected_patch"] == os.path.join(REJECTED_DIR, "iter-2.patch")
    assert "+x = 2" in (tmp_path / row["rejected_patch"]).read_text(encoding="utf-8")


def test_silent_pre_push_test_failure_is_not_mislabelled_as_scope_guard_refusal(tmp_path: Path) -> None:
    ledger = tmp_path / "executions.jsonl"
    context = FlowContext(repo_dir=str(tmp_path), execution_branch=EXEC_TARGET)
    outcome = ResolverOutcome(
        tests_passed=False,
        error="pre-push tests failed",
        rejected_patch=os.path.join(REJECTED_DIR, "iter-2.patch"),
    )

    _record_rejected_attempt(context, str(ledger), EXEC_TARGET, 2, outcome)

    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["action"] == "Review Loop iteration 2 resolver change rejected: pre-push tests failed"
    assert rows[0]["error_context"] is None


def test_act_on_out_of_touch_set_halts_when_requested_path_is_excluded_by_intent(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    _, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    _seed_plan_rows(work, [PLAN_ROW])
    before_origin = _origin_head(work)
    resolver_calls: list[Any] = []
    rt, state, _ = _make_runtime(
        work,
        {"scope": ["src/app.py"], "out_of_scope": ["tests/test_app.py"]},
        lambda *args: resolver_calls.append(args),
    )

    continued = loop_resolver_step._act_on_out_of_touch_set(rt, state, TEST_REQUEST)

    assert continued is False
    assert resolver_calls == []
    assert _origin_head(work) == before_origin
    assert state.blocked_on is not None
    assert state.blocked_on["kind"] == "out-of-touch-set"
    assert state.blocked_on["finding_ids"] == [FINDING.id]
    assert state.blocked_on["paths"] == ["tests/test_app.py"]
    assert "tests/test_app.py" in state.blocked_on["reason"]
    assert "excluded by the intent" in state.blocked_on["reason"]


def test_act_on_out_of_touch_set_halts_when_prior_widening_already_exhausted(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    _, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    prior_widening = {
        **PLAN_ROW,
        "ledger_revision": 2,
        "scope_expansion": [{"path": "tests/test_app.py", "reason": "finding R0-F1"}],
    }
    _seed_plan_rows(work, [PLAN_ROW, prior_widening])
    before_origin = _origin_head(work)
    resolver_calls: list[Any] = []
    rt, state, _ = _make_runtime(
        work,
        {"scope": ["src/app.py", "tests/test_app.py (new)"]},
        lambda *args: resolver_calls.append(args),
    )

    continued = loop_resolver_step._act_on_out_of_touch_set(rt, state, TEST_REQUEST)

    assert continued is False
    assert resolver_calls == []
    assert _origin_head(work) == before_origin
    assert len(_plan_rows_on_origin(work)) == 2
    assert state.blocked_on is not None
    assert state.blocked_on["kind"] == "out-of-touch-set"
    assert "widening already tried for tests/test_app.py" in state.blocked_on["reason"]


def test_act_on_out_of_touch_set_halts_when_repeated_after_widening_in_same_iteration(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    _, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    _seed_plan_rows(work, [PLAN_ROW])
    resolver_calls: list[Any] = []

    def repeat_request(*, findings, **_kwargs: Any) -> dict[str, Any]:
        resolver_calls.append([f.id for f in findings])
        return {
            "dispositions": [
                {
                    "id": FINDING.id,
                    "severity": FINDING.severity,
                    "path": FINDING.path,
                    "line": FINDING.line,
                    "summary": FINDING.summary,
                    "disposition": "open",
                    "evidence": "requires out-of-touch-set edit: tests/test_app.py",
                }
            ],
            "pushed": False,
        }

    rt, state, _ = _make_runtime(work, {"scope": ["src/app.py", "tests/test_app.py (new)"]}, repeat_request)

    continued = loop_resolver_step._act_on_out_of_touch_set(rt, state, TEST_REQUEST)

    assert continued is False
    assert resolver_calls == [[FINDING.id]]
    assert len(_plan_rows_on_origin(work)) == 2
    assert state.blocked_on is not None
    assert state.blocked_on["kind"] == "out-of-touch-set"
    assert "already widened in this iteration" in state.blocked_on["reason"]
