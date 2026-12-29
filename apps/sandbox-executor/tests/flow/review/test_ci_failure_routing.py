from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.approval_gates import RED, PipelineGate, pipeline_gate_of, record_pipeline_gate
from sandbox_executor.flow.review.ci_failure_routing import (
    BLOCK,
    CI_NOISE_RERUNS,
    DEFECT,
    MAIN_BASELINE,
    NOISE_CANCELLED,
    NOISE_INFRA,
    NOISE_TIMING,
    RERUN,
    RESOLVE,
    FailedRun,
    _failed_runs_from_status,
    _last_routing,
    _reruns_spent,
    baseline_block_of,
    classify_ci_failure,
    failed_runs_from_record,
    note_rerun,
    record_routing,
    retire_baseline_block,
    route_failure,
)
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.review_accounting import accounting_of

HEAD = "a" * 40


def _ctx(tmp_path: Path) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    return FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-1-A/E-1-A/_", agent="a", model="m")


def _lookup(steps: dict[str, list[str]]) -> Any:
    def lookup(check: dict[str, Any]) -> dict[str, Any] | None:
        failed = steps.get(check["name"])
        if failed is None:
            return None
        gate = bool(failed) and all(s.startswith("CI Timing Gate") for s in failed)
        return {"name": check["name"], "failed_steps": failed, "duration_seconds": None, "timing_gate": gate}

    return lookup


FAILED_TEST_RUN = FailedRun("test", "11", "failure")


@pytest.mark.parametrize(
    ("runs", "steps", "expected"),
    [
        ([FAILED_TEST_RUN], {"test": ["CI Timing Gate (fast suite)"]}, NOISE_TIMING),
        ([replace(FAILED_TEST_RUN, conclusion="startup_failure")], {}, NOISE_INFRA),
        ([FAILED_TEST_RUN], {"test": ["Set up job", "Post Checkout"]}, NOISE_INFRA),
        ([replace(FAILED_TEST_RUN, conclusion="cancelled"), FailedRun("lint", "12", "stale")], {}, NOISE_CANCELLED),
        ([FAILED_TEST_RUN], {"test": ["Run tests"]}, DEFECT),
        (
            [FAILED_TEST_RUN, FailedRun("lint", "12", "failure")],
            {"test": ["CI Timing Gate"], "lint": ["Run tests"]},
            DEFECT,
        ),
        (
            [FAILED_TEST_RUN, FailedRun("lint", "12", "failure")],
            {"test": ["CI Timing Gate"], "lint": ["Checkout"]},
            DEFECT,
        ),
        ([FAILED_TEST_RUN], {}, DEFECT),
        ([FAILED_TEST_RUN], {"test": []}, DEFECT),
        ([replace(FAILED_TEST_RUN, run_id=None)], {"test": ["CI Timing Gate"]}, DEFECT),
        (
            [FailedRun(f"j{i}", str(i), "failure") for i in range(6)],
            {f"j{i}": ["CI Timing Gate"] for i in range(6)},
            DEFECT,
        ),
        ([], {}, DEFECT),
    ],
    ids=[
        "timing",
        "infra-conclusion",
        "setup-steps",
        "cancelled",
        "test-step",
        "timing-and-test",
        "timing-and-infra",
        "unreadable",
        "no-failed-step",
        "no-run-id",
        "too-many-jobs",
        "no-run",
    ],
)
def test_classification_fails_safe(runs: list[FailedRun], steps: dict[str, list[str]], expected: str) -> None:
    assert classify_ci_failure(runs, _lookup(steps)) == expected


def test_failed_runs_from_the_stage4_and_stage5_shapes() -> None:
    status = {
        "checks": [
            {"name": "test", "bucket": "fail", "state": "FAILURE", "link": "https://x/actions/runs/11/job/1"},
            {"name": "lint", "bucket": "cancel", "link": "https://x/actions/runs/12/job/2"},
            {"name": "ok", "bucket": "pass", "link": "https://x/actions/runs/13/job/3"},
            {"name": "ext", "bucket": "fail", "link": "https://ci.example/build/4"},
        ]
    }
    others = [FailedRun("lint", "12", "cancelled"), FailedRun("ext", None, "failure")]
    assert _failed_runs_from_status(status) == [FAILED_TEST_RUN, *others]
    record = {
        "runs": [
            {"name": "test", "run_id": 11, "conclusion": "failure"},
            {"name": "ok", "run_id": 13, "conclusion": "success"},
            {"name": "slow", "run_id": 14, "conclusion": "in_progress"},
        ]
    }
    assert failed_runs_from_record(record) == [FAILED_TEST_RUN]


def test_one_rerun_per_run_id_and_head(tmp_path: Path) -> None:
    ctx, runs = _ctx(tmp_path), [FAILED_TEST_RUN]
    assert route_failure(ctx, HEAD, NOISE_TIMING, runs) == RERUN
    note_rerun(ctx, HEAD, ["11"])
    assert _reruns_spent(ctx, HEAD, "11") == 1
    assert route_failure(ctx, HEAD, NOISE_TIMING, runs) == RESOLVE
    assert route_failure(ctx, "b" * 40, NOISE_TIMING, runs) == RERUN
    assert route_failure(ctx, HEAD, DEFECT, [replace(FAILED_TEST_RUN, run_id="99")]) == RESOLVE
    assert route_failure(ctx, HEAD, NOISE_INFRA, [replace(FAILED_TEST_RUN, run_id=None)]) == RESOLVE
    assert FlowContext.from_dict(ctx.to_dict()).review_state["ci_routing"]["reruns"][HEAD] == {"11": 1}


def test_record_routing_classifies_the_gate_and_appends_one_row(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    record_pipeline_gate(ctx, PipelineGate(HEAD, RED, ("11",)))
    last = record_routing(ctx, HEAD, NOISE_TIMING, RERUN, [FAILED_TEST_RUN])
    gate = pipeline_gate_of(ctx)
    assert gate is not None and gate.classification == NOISE_TIMING
    rows = read_merged_rows(str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"))
    assert len(rows) == 1 and rows[0]["action_id"] == last["action_id"]
    assert rows[0]["ci_failure_routing"]["decision"] == RERUN
    assert _last_routing(ctx) == last


def test_record_routing_leaves_another_heads_gate_alone(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    record_pipeline_gate(ctx, PipelineGate("b" * 40, RED))
    record_routing(ctx, HEAD, DEFECT, RESOLVE, [FAILED_TEST_RUN])
    gate = pipeline_gate_of(ctx)
    assert gate is not None and gate.classification is None


def test_a_noise_rerun_counts_one_rerun_and_one_ci_noise_churn(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    note_rerun(ctx, HEAD, ["11"])
    record_routing(ctx, HEAD, NOISE_INFRA, RERUN, [FAILED_TEST_RUN])
    record_routing(ctx, HEAD, NOISE_INFRA, RESOLVE, [FAILED_TEST_RUN])
    accounting = accounting_of(FlowContext.from_dict(ctx.to_dict()))
    assert accounting is not None
    assert (accounting["pipeline_reruns"], accounting["non_defect_churn"]["ci_noise"]) == (1, 1)


def test_a_defect_routing_counts_no_churn(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    record_routing(ctx, HEAD, DEFECT, RESOLVE, [FAILED_TEST_RUN])
    assert accounting_of(ctx) is None


def test_a_main_baseline_failure_is_blocked_never_rerun_or_resolved(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    assert route_failure(ctx, HEAD, MAIN_BASELINE, [FAILED_TEST_RUN]) == BLOCK
    assert route_failure(ctx, HEAD, MAIN_BASELINE, [replace(FAILED_TEST_RUN, run_id=None)]) == BLOCK
    assert route_failure(ctx, HEAD, DEFECT, [FAILED_TEST_RUN]) == RESOLVE


def test_a_baseline_block_holds_only_for_the_routed_head_while_its_gate_is_red(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    assert baseline_block_of(ctx, HEAD) is None
    record_pipeline_gate(ctx, PipelineGate(HEAD, RED, ("11",)))
    record_routing(ctx, HEAD, MAIN_BASELINE, BLOCK, [FAILED_TEST_RUN])
    gate = pipeline_gate_of(ctx)
    assert gate is not None and gate.classification == MAIN_BASELINE
    assert baseline_block_of(ctx, HEAD) == {"head_sha": HEAD, "finding_ids": [], "reason": MAIN_BASELINE}
    assert baseline_block_of(FlowContext.from_dict(ctx.to_dict()), HEAD) == baseline_block_of(ctx, HEAD)
    assert baseline_block_of(ctx, "b" * 40) is None
    assert baseline_block_of(ctx, None) is None
    record_pipeline_gate(ctx, PipelineGate(HEAD, "green"))
    assert baseline_block_of(ctx, HEAD) is None


def test_a_later_routing_of_the_head_ends_its_baseline_block(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    record_pipeline_gate(ctx, PipelineGate(HEAD, RED, ("11",)))
    record_routing(ctx, HEAD, MAIN_BASELINE, BLOCK, [FAILED_TEST_RUN])
    record_routing(ctx, HEAD, DEFECT, RESOLVE, [FAILED_TEST_RUN])
    assert baseline_block_of(ctx, HEAD) is None


def test_a_baseline_block_counts_no_rerun_and_no_churn(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    record_routing(ctx, HEAD, MAIN_BASELINE, BLOCK, [FAILED_TEST_RUN])
    assert accounting_of(ctx) is None
    assert _reruns_spent(ctx, HEAD, "11") == 0


def test_a_retired_baseline_block_halts_nothing_and_every_other_routing_is_kept(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    record_pipeline_gate(ctx, PipelineGate(HEAD, RED, ("11",)))
    retire_baseline_block(ctx)
    record_routing(ctx, HEAD, MAIN_BASELINE, BLOCK, [FAILED_TEST_RUN])
    retire_baseline_block(ctx)
    assert _last_routing(ctx) is None and baseline_block_of(ctx, HEAD) is None
    last = record_routing(ctx, HEAD, DEFECT, RESOLVE, [FAILED_TEST_RUN])
    retire_baseline_block(ctx)
    assert _last_routing(ctx) == last


@pytest.mark.parametrize(
    ("cls", "limit"),
    [(NOISE_TIMING, 1), (NOISE_INFRA, 2), (NOISE_CANCELLED, 3)],
    ids=["timing", "infra", "cancelled"],
)
def test_per_class_rerun_limits_reset_on_new_head(tmp_path: Path, cls: str, limit: int) -> None:
    assert CI_NOISE_RERUNS == 1
    ctx, runs = _ctx(tmp_path), [FAILED_TEST_RUN]
    for attempt in range(1, limit + 1):
        assert route_failure(ctx, HEAD, cls, runs) == RERUN
        note_rerun(ctx, HEAD, ["11"])
        assert _reruns_spent(ctx, HEAD, "11") == attempt
    assert route_failure(ctx, HEAD, cls, runs) == RESOLVE
    assert route_failure(ctx, "b" * 40, cls, runs) == RERUN


def test_repeated_reruns_increment_accounting_once_per_attempt_and_dedupe_same_spent(tmp_path: Path) -> None:
    ctx, runs = _ctx(tmp_path), [replace(FAILED_TEST_RUN, conclusion="cancelled")]
    for _ in range(3):
        note_rerun(ctx, HEAD, ["11"])
        record_routing(ctx, HEAD, NOISE_CANCELLED, RERUN, runs)
    record_routing(ctx, HEAD, NOISE_CANCELLED, RERUN, runs)
    record_routing(ctx, HEAD, NOISE_CANCELLED, RESOLVE, runs)
    accounting = accounting_of(FlowContext.from_dict(ctx.to_dict()))
    assert accounting is not None
    assert (accounting["pipeline_reruns"], accounting["non_defect_churn"]["ci_noise"]) == (3, 3)
