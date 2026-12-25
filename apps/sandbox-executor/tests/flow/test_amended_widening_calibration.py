from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.calibration.predicted import PredictedMetrics
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.approval_gates import diff_gate_of
from sandbox_executor.flow.review.loop import run_review_loop
from sandbox_executor.flow.review.plan_correction_facts import _plan_rows_of_both_branches
from sandbox_executor.ledger import read_merged_rows, validate_ledger_unique_ids
from sandbox_executor.out_of_touch_set_evidence import OutOfTouchSetRequest, WidenDecision, widened_plan_row
from sandbox_executor.plan_paths import is_row_of_plan, plan_file_for_branch
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.flow.review.test_loop_out_of_touch_set import (
    NEEDS_TEST_FILE,
    PLAN_ROW,
    _run_loop,
    _ScriptedResolver,
    _seed_plan_rows,
)
from tests.process_helpers import write_json_lines
from tests.review_fakes import FakeEnsemble, with_clean_peers
from tests.review_flow_repo import flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

INTENT = "I-1798065000-amend"
PLAN_ID = "P-1798065920-CLA-CF5.2"
PLAN_BRANCH = f"{INTENT}/{PLAN_ID}/_"
EXEC_BRANCH = f"{INTENT}/{PLAN_ID}/E-1798066000-CLA-CF5.2/_"
PLANS = "holon-knowledge/ledger/plans.jsonl"
FRAGMENT = f"holon-knowledge/ledger/pending/plans/{INTENT}.jsonl"
PLAN_FILE = plan_file_for_branch(PLAN_BRANCH)
PLANNED_EV = 10.9425
AMENDED_EV = 10.59
PLANNED_ROW = {
    "intent_branch": f"{INTENT}/_",
    "plan_id": PLAN_ID,
    "plan_file": PLAN_FILE,
    "created_at": "2026-12-24T00:00:00Z",
    "p_success": 0.75,
    "ev": PLANNED_EV,
    "touch_set": [{"path": "src/app.py"}],
}


def _write_plan_file(work: Path, ev: float) -> None:
    path = work / PLAN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"## Overall Plan Metrics\n\n| metric | value |\n| --- | --- |\n| ev_pred | {ev} |\n", "utf-8")


def _append_row(work: Path, rel: str, row: dict[str, Any]) -> None:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def _commit_and_push(work: Path, branch: str, message: str) -> None:
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", message)
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")


def _review_widening(work: Path, path: str, created_at: str) -> dict[str, Any]:
    rows = _plan_rows_of_both_branches(str(work), EXEC_BRANCH, PLAN_BRANCH)
    request = OutOfTouchSetRequest((path,), ("R1-F1",), ((path, "R1-F1"),), ())
    decision = WidenDecision("widen", (path,), "proven")
    row = widened_plan_row(
        [row for row in rows if is_row_of_plan(row, PLAN_BRANCH)], None, decision, request, created_at
    )
    assert row is not None
    return row


def _amend_in_place(work: Path) -> None:
    _git(work, "checkout", "-q", PLAN_BRANCH)
    _write_plan_file(work, AMENDED_EV)
    # why: a branch written before plan rows were numbered across branches reuses the widening's revision.
    amended = {**PLANNED_ROW, "ledger_revision": 2, "ev": AMENDED_EV, "created_at": "2026-12-24T03:20:00Z"}
    _append_row(work, FRAGMENT, amended)
    _commit_and_push(work, PLAN_BRANCH, "plan: amend in place")
    _git(work, "checkout", "-q", EXEC_BRANCH)
    _git(work, "merge", "-q", "--no-edit", PLAN_BRANCH)


def _run_flow(tmp_path: Path, *, amended: bool) -> Path:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(tmp_path, "init", "-q", "-b", PLAN_BRANCH, str(work))
    _git(work, "remote", "add", "origin", str(origin))
    write_json_lines(work / PLANS, [PLANNED_ROW])
    _write_plan_file(work, PLANNED_EV)
    _commit_and_push(work, PLAN_BRANCH, "plan: create")
    _git(work, "checkout", "-q", "-b", EXEC_BRANCH)
    _append_row(work, PLANS, _review_widening(work, "tests/test_app.py", "2026-12-24T00:20:00Z"))
    _commit_and_push(work, EXEC_BRANCH, "review: widen")
    if amended:
        _amend_in_place(work)
    _append_row(work, FRAGMENT, _review_widening(work, "docs/guide.md", "2026-12-24T04:49:00Z"))
    _commit_and_push(work, EXEC_BRANCH, "review: widen again")
    return work


def _plan_rows(work: Path) -> list[dict[str, Any]]:
    return [row for row in read_merged_rows(str(work / PLANS)) if is_row_of_plan(row, PLAN_BRANCH)]


@pytest.mark.parametrize(("amended", "ev", "row_count"), [(True, AMENDED_EV, 4), (False, PLANNED_EV, 3)])
def test_widening_amendment_widening_then_calibration_reads_the_current_metrics(
    tmp_path: Path, amended: bool, ev: float, row_count: int
) -> None:
    work = _run_flow(tmp_path, amended=amended)

    predicted, record = PredictedMetrics.from_plan(PLAN_BRANCH, str(work))

    assert predicted.ev == ev
    assert record["ledger_revision"] == 3
    assert record["touch_set"][-1] == {"path": "docs/guide.md"}
    assert len(_plan_rows(work)) == row_count
    validate_ledger_unique_ids(read_merged_rows(str(work / PLANS)))


def test_the_second_widening_records_the_amended_metrics(tmp_path: Path) -> None:
    work = _run_flow(tmp_path, amended=True)

    first_widening, amendment, second_widening = _plan_rows(work)[1:]

    assert (first_widening["ev"], amendment["ev"], second_widening["ev"]) == (PLANNED_EV, AMENDED_EV, AMENDED_EV)
    assert first_widening["ledger_revision"] == amendment["ledger_revision"] == 2


REPLAN_WAY_ON = "the way on is a re-plan that records it in the touch set"
WIDENED_TEST = "tests/test_app.py"


def _clean_review_loop(work: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], FlowContext, Any]:
    def real_head(repo_dir: str, review_target: str) -> tuple[ReviewTarget, None]:
        return ReviewTarget(review_target, review_target, _git(work, "rev-parse", "HEAD")), None

    ctx = _ensemble_ctx(work, intent_data={"scope": ["src/app.py"]})
    resolver = _ScriptedResolver([ctx], work, [None])
    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", real_head)
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=3,
            ensemble_size=3,
            run_ensemble_fn=FakeEnsemble(lambda size: with_clean_peers([])),
            run_resolver_fn=resolver,
        )
    return res, ctx, resolver


def _assert_one_refused_round_naming_the_replan(ctx: FlowContext, resolver: Any) -> None:
    assert sum("Starting review iteration" in line for line in ctx.logs) == 1
    assert resolver.calls == []
    gate = diff_gate_of(ctx)
    assert gate is not None and gate.approved is False
    reason = ctx.review_state["blocked_on"]["reason"]
    assert f"{WIDENED_TEST} (no host record of a widening for P-200-plan; {REPLAN_WAY_ON})" in reason


@pytest.fixture
def review_work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    _, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    _seed_plan_rows(work, [PLAN_ROW])
    return work


def _widen_with_this_engine(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res, _ctx, _resolver = _run_loop(work, monkeypatch, [NEEDS_TEST_FILE, None], {"scope": ["src/app.py"]}, 1)
    assert not res.get("blocked_on")
    assert (Path(os.environ["HOME"]) / ".holon" / "flow-trust").is_dir()


def test_a_widening_by_an_older_engine_ends_in_one_round_naming_the_replan(
    review_work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    older_correction = {**PLAN_ROW, "ledger_revision": 2, "touch_set": [*PLAN_ROW["touch_set"], {"path": WIDENED_TEST}]}
    (review_work / "tests").mkdir(exist_ok=True)
    (review_work / WIDENED_TEST).write_text("def test_app():\n    assert True\n", encoding="utf-8")
    _git(review_work, "add", WIDENED_TEST)
    _seed_plan_rows(review_work, [PLAN_ROW, older_correction])

    _res, ctx, resolver = _clean_review_loop(review_work, monkeypatch)

    _assert_one_refused_round_naming_the_replan(ctx, resolver)


def test_a_lost_state_file_after_a_restart_ends_in_one_round_naming_the_replan(
    review_work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _widen_with_this_engine(review_work, monkeypatch)
    shutil.rmtree(Path(os.environ["HOME"]) / ".holon" / "flow-trust")

    _res, ctx, resolver = _clean_review_loop(review_work, monkeypatch)

    _assert_one_refused_round_naming_the_replan(ctx, resolver)


def test_a_flow_resumed_on_another_machine_ends_in_one_round_naming_the_replan(
    review_work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _widen_with_this_engine(review_work, monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "other-machine"))

    _res, ctx, resolver = _clean_review_loop(review_work, monkeypatch)

    _assert_one_refused_round_naming_the_replan(ctx, resolver)


def test_the_same_machine_keeps_the_widening_and_approves(review_work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _widen_with_this_engine(review_work, monkeypatch)

    _res, ctx, resolver = _clean_review_loop(review_work, monkeypatch)

    gate = diff_gate_of(ctx)
    assert gate is not None and gate.approved is True
    assert resolver.calls == [] and "blocked_on" not in ctx.review_state
