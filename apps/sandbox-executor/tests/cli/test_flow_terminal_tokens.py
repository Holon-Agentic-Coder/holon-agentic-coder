from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands._flow_terminal_tokens import stage_token_totals
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint


def _context(**token_usage: Any) -> FlowContext:
    context = FlowContext(target_worktree=".")
    context.token_usage.update(token_usage)
    return context


def test_counted_scopes_sum_per_stage_and_other_scopes_are_ignored() -> None:
    context = _context(
        execute={"input_tokens": 1, "output_tokens": 2},
        turn_1={"input_tokens": 1000, "output_tokens": 1000},
        totals={"input_tokens": 5000, "output_tokens": 5000},
        review={"input_tokens": 3, "output_tokens": 4},
    )
    context.token_usage["execute:E-1"] = {"input_tokens": 10, "output_tokens": 20, "cached_tokens": 99}
    context.token_usage["execute:E-2"] = {"input_tokens": 100, "output_tokens": 200}
    context.token_usage["other:x"] = {"input_tokens": 7, "output_tokens": 7}
    assert stage_token_totals(context) == {
        "execute": {"tokens_in": 111, "tokens_out": 222},
        "review": {"tokens_in": 3, "tokens_out": 4},
    }


@pytest.mark.parametrize("count", [True, 2.5, "3", None])
def test_a_non_integer_count_counts_as_zero(count: Any) -> None:
    context = _context(execute={"input_tokens": count, "output_tokens": 5})
    assert stage_token_totals(context) == {"execute": {"tokens_in": 0, "tokens_out": 5}}


def test_an_absent_output_count_counts_as_zero() -> None:
    assert stage_token_totals(_context(plan={"input_tokens": 9})) == {"plan": {"tokens_in": 9, "tokens_out": 0}}


def test_a_non_mapping_usage_is_skipped() -> None:
    assert stage_token_totals(_context(execute=12)) == {}


def test_nothing_reported_gives_no_totals() -> None:
    assert stage_token_totals(_context()) == {}


def test_a_stage_payload_token_usage_is_picked_up_through_the_sync() -> None:
    context = _context()
    context.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={"token_usage": {"input_tokens": 40, "output_tokens": 8}},
    )
    assert stage_token_totals(context) == {"review": {"tokens_in": 40, "tokens_out": 8}}


def test_scopes_survive_a_checkpoint_round_trip_without_double_counting(tmp_path: Path) -> None:
    context = _context()
    context.token_usage["execute:E-1"] = {"input_tokens": 10, "output_tokens": 20}
    saved_path = save_checkpoint(context, str(tmp_path / "checkpoint.json"))
    reloaded = load_checkpoint(saved_path).context
    expected = {"execute": {"tokens_in": 10, "tokens_out": 20}}
    assert stage_token_totals(reloaded) == expected
    assert stage_token_totals(reloaded) == expected
    assert reloaded.token_usage["totals"] == {"input_tokens": 10, "output_tokens": 20}
