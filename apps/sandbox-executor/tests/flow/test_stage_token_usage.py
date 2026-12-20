from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.stage_token_usage import record_runner_usage, usage_of_summary_row


def test_no_row_has_no_usage() -> None:
    assert usage_of_summary_row(None) == {}


def test_integer_runner_counts_are_kept_and_other_fields_dropped() -> None:
    row = {
        "status": "success",
        "entropy": 3.0,
        "input_tokens": 10,
        "output_tokens": 4,
        "cached_tokens": 2,
        "tokens": 16,
    }
    assert usage_of_summary_row(row) == {"input_tokens": 10, "output_tokens": 4, "cached_tokens": 2}


@pytest.mark.parametrize("value", [True, 1.5, "10", None])
def test_a_non_integer_count_is_dropped(value: Any) -> None:
    assert usage_of_summary_row({"input_tokens": value, "output_tokens": 4}) == {"output_tokens": 4}


def test_a_row_without_counts_has_no_usage() -> None:
    assert usage_of_summary_row({"status": "success"}) == {}


def test_runner_usage_is_recorded_under_the_stage_and_execution_scope() -> None:
    context = FlowContext()
    record_runner_usage(context, "execute", "E-1", {"input_tokens": 10, "output_tokens": 4})
    assert context.token_usage == {"execute:E-1": {"input_tokens": 10, "output_tokens": 4}}


def test_reading_the_same_row_again_overwrites_instead_of_adding() -> None:
    context = FlowContext()
    row = {"input_tokens": 10, "output_tokens": 4}
    record_runner_usage(context, "execute", "E-1", row)
    record_runner_usage(context, "execute", "E-1", row)
    assert context.token_usage == {"execute:E-1": {"input_tokens": 10, "output_tokens": 4}}


def test_a_new_execution_id_adds_a_second_scope() -> None:
    context = FlowContext()
    record_runner_usage(context, "execute", "E-1", {"input_tokens": 10})
    record_runner_usage(context, "execute", "E-2", {"input_tokens": 7})
    assert context.token_usage == {"execute:E-1": {"input_tokens": 10}, "execute:E-2": {"input_tokens": 7}}


def test_an_empty_usage_records_nothing() -> None:
    context = FlowContext()
    record_runner_usage(context, "execute", "E-1", {"status": "failure"})
    record_runner_usage(context, "execute", "E-2", None)
    assert context.token_usage == {}
