from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.claude_json_output import decode_claude_json_output
from sandbox_executor.flow_observability import (
    DEFAULT_LOG_RELPATH,
    NOT_MEASURED,
    TURN_OBSERVABILITY_SCHEMA,
    build_turn_record,
    read_observability_rows,
    summarise_flow_observability,
)
from sandbox_executor.flow_observability_overhead import (
    append_overhead_record,
    build_overhead_record,
    merge_overhead_into_summary,
)
from sandbox_executor.turn_telemetry import TokenUsage
from sandbox_executor.turns import TurnConfig, TurnResult, run_turn

from tests.test_claude_json_output import CLAUDE_RESULT_STDOUT
from tests.test_flow_observability import _FakeClock, _FakeProcess
from tests.test_flow_observability_overhead import _flow_timing_output

MODEL_ENTRY_KEYS = {"turns", "tokens_in", "tokens_out", "tokens_cached_read", "tokens_cache_write"}
STAGE_ENTRY_KEYS = {"turns", "wall_seconds", "tokens_in", "tokens_out", "buckets", "largest_bucket", "tokens_by_model"}
OPUS, CODEX, HAIKU = "claude-opus-5-5", "gpt-5-codex", "claude-haiku-5-5"


def _turn_row(stage: str, model: str | None, **token_counts: int | str) -> dict[str, Any]:
    row: dict[str, Any] = {
        "timestamp_utc": "2026-12-29T09:00:00+00:00",
        "stage": stage,
        "runner": "claude",
        "wall_seconds": 1.0,
        "tool_calls": [],
        "edits": [],
        "test_runs": [],
        **token_counts,
    }
    return row if model is None else {**row, "model": model}


def _counts(tokens_in: int, tokens_out: int, cached_read: int, cache_write: int) -> dict[str, int]:
    return {
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens_cached_read": cached_read,
        "tokens_cache_write": cache_write,
    }


def _model_entry(turns: int, *figures: int | str) -> dict[str, int | str]:
    tokens_in, tokens_out, cached_read, cache_write = figures
    return {
        "turns": turns,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens_cached_read": cached_read,
        "tokens_cache_write": cache_write,
    }


def _model_line(model: str, entry: dict[str, int | str]) -> str:
    return (
        f"  model {model}: turns {entry['turns']}, tokens_in {entry['tokens_in']}, tokens_out {entry['tokens_out']}, "
        f"tokens_cached_read {entry['tokens_cached_read']}, tokens_cache_write {entry['tokens_cache_write']}"
    )


def _flow_timing_arguments(tmp_path: Path, rows: Sequence[dict[str, Any]], overhead_stage: str | None) -> list[str]:
    turns_path = tmp_path / "turns.jsonl"
    turns_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    if overhead_stage is None:
        return ["--log", str(turns_path)]
    overhead_path = tmp_path / "custom_overhead.jsonl"
    overhead_row = build_overhead_record(overhead_stage, "ci_wait", 5.0, timestamp_utc="2026-12-29T09:01:00+00:00")
    append_overhead_record(overhead_path, overhead_row)
    return ["--log", str(turns_path), "--overhead-log", str(overhead_path)]


def _stage_block(text: str, stage: str) -> list[str]:
    lines = text.splitlines()
    start = lines.index(next(line for line in lines if line.startswith(f"stage {stage}:")))
    following = lines[start + 1 :]
    end = next(index for index, line in enumerate(following) if not line.startswith("  "))
    return [lines[start], *following[:end]]


def _row_of_a_stubbed_claude_turn(tmp_path: Path, claude_stdout: str, model: str) -> dict[str, Any]:
    process = _FakeProcess(claude_stdout.encode("utf-8") + b"\n")
    config = TurnConfig(
        stage="plan",
        cwd=str(tmp_path),
        clock=_FakeClock([10.0, 12.5]),
        popen_factory=lambda *_args, **_kwargs: process,
        tool_sampler=None,
        child_lister=None,
    )
    run_turn(["claude", "--model", model], config=config)
    (row,) = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)
    return row


def _claude_stdout_with_usage_of_a_second_model(model: str, model_usage: dict[str, int]) -> str:
    payload = json.loads(CLAUDE_RESULT_STDOUT)
    payload["modelUsage"][model] = model_usage
    return json.dumps(payload)


def test_a_stubbed_claude_turn_carries_both_cache_counts_to_the_row_and_to_flow_timing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    row = _row_of_a_stubbed_claude_turn(tmp_path, CLAUDE_RESULT_STDOUT, HAIKU)
    assert {field: row.get(field) for field in sorted(MODEL_ENTRY_KEYS - {"turns"})} == {
        "tokens_cache_write": 10929,
        "tokens_cached_read": 11950,
        "tokens_in": 2,
        "tokens_out": 4,
    }
    assert "tokens_by_model" not in row
    log_path = tmp_path / DEFAULT_LOG_RELPATH

    expected = _model_entry(1, 2, 4, 11950, 10929)
    payload = json.loads(_flow_timing_output(capsys, "--log", str(log_path), "--json"))
    assert payload["stages"]["plan"]["tokens_by_model"] == {"claude-haiku-5-5": expected}
    text = _flow_timing_output(capsys, "--log", str(log_path))
    assert _stage_block(text, "plan")[1] == _model_line("claude-haiku-5-5", expected)


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (TokenUsage(5, 6, cached_tokens=0, cache_write_tokens=0), (5, 6, 0, 0)),
        (TokenUsage(5, 6), (5, 6, NOT_MEASURED, NOT_MEASURED)),
        (None, (NOT_MEASURED, NOT_MEASURED, NOT_MEASURED, NOT_MEASURED)),
        (TokenUsage(5, 6, cached_tokens=7), (5, 6, 7, NOT_MEASURED)),
        (TokenUsage(cache_write_tokens=9), (NOT_MEASURED, NOT_MEASURED, NOT_MEASURED, 9)),
    ],
)
def test_a_row_keeps_a_reported_zero_and_reads_not_measured_for_a_count_no_runner_reported(
    usage: TokenUsage | None, expected: tuple[int | str, ...]
) -> None:
    result = TurnResult(returncode=0, elapsed_seconds=1.0, token_usage=usage)
    row = build_turn_record(SimpleNamespace(stage="execute"), result, "", "2026-12-29T09:00:00+00:00")
    recorded = (
        row.get("tokens_in"),
        row.get("tokens_out"),
        row.get("tokens_cached_read"),
        row.get("tokens_cache_write"),
    )
    assert recorded == expected
    assert [type(count) for count in recorded] == [type(count) for count in expected]


PER_MODEL_ROWS = [
    _turn_row("plan", OPUS, **_counts(13, 17, 19, 23)),
    _turn_row("execute", OPUS, **_counts(101, 203, 3007, 40011)),
    _turn_row("execute", CODEX, **_counts(5003, 601, 70001, 811)),
    _turn_row("execute", OPUS, **_counts(109, 227, 3301, 41017)),
]
PER_MODEL_ENTRIES = {
    "plan": {OPUS: _model_entry(1, 13, 17, 19, 23)},
    "execute": {OPUS: _model_entry(2, 210, 430, 6308, 81028), CODEX: _model_entry(1, 5003, 601, 70001, 811)},
}


def test_each_stage_shows_the_four_token_types_per_model_as_sums_of_that_model_only() -> None:
    stages = summarise_flow_observability(PER_MODEL_ROWS)["stages"]
    assert {stage: entry.get("tokens_by_model") for stage, entry in stages.items()} == PER_MODEL_ENTRIES
    assert list(stages["execute"]["tokens_by_model"]) == [OPUS, CODEX]
    assert (stages["execute"]["tokens_in"], stages["execute"]["tokens_out"]) == (5213, 1031)


def test_no_figure_adds_two_token_types_and_no_stage_total_exists_for_a_cache_type() -> None:
    stages = summarise_flow_observability(PER_MODEL_ROWS)["stages"]
    for stage_entry in stages.values():
        assert set(stage_entry) == STAGE_ENTRY_KEYS
        for model_entry in stage_entry["tokens_by_model"].values():
            assert set(model_entry) == MODEL_ENTRY_KEYS


def test_the_text_prints_one_line_per_model_directly_below_its_stage_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = _flow_timing_output(capsys, *_flow_timing_arguments(tmp_path, PER_MODEL_ROWS, None))
    for stage, entries in PER_MODEL_ENTRIES.items():
        block = _stage_block(text, stage)
        assert block[1 : 1 + len(entries)] == [_model_line(model, entry) for model, entry in entries.items()]
        assert block[1 + len(entries)].startswith("  buckets: ")


def test_the_schema_document_shows_the_figures_and_lines_that_flow_timing_gives(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    document = (Path(__file__).resolve().parents[3] / "docs" / "observability_schema.md").read_text(encoding="utf-8")
    json_examples = re.findall(r"```json\n(.*?)\n```", document, flags=re.DOTALL)
    (shown,) = [json.loads(example)["stages"]["execute"] for example in json_examples if "tokens_by_model" in example]
    given = summarise_flow_observability(PER_MODEL_ROWS)["stages"]["execute"]
    assert shown == {key: given[key] for key in shown}
    assert list(shown["tokens_by_model"]) == list(given["tokens_by_model"])
    text = _flow_timing_output(capsys, *_flow_timing_arguments(tmp_path, PER_MODEL_ROWS, None))
    assert "\n".join(_stage_block(text, "execute")[:3]) in document


SUM_OF_THE_MEASURED_TURNS = ("7331", "8340", "9173")
ROWS_WITH_A_TURN_WITHOUT_A_COUNT = [
    _turn_row("execute", OPUS, **_counts(7331, 211, 9173, 419)),
    _turn_row("execute", OPUS, tokens_out=223, tokens_cache_write=431),
    _turn_row("execute", CODEX, **_counts(1009, 307, 503, 601)),
]


@pytest.mark.parametrize("overhead_stage", [None, "execute"])
def test_a_turn_without_a_count_never_lets_the_sum_of_the_other_turns_show_as_complete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], overhead_stage: str | None
) -> None:
    arguments = _flow_timing_arguments(tmp_path, ROWS_WITH_A_TURN_WITHOUT_A_COUNT, overhead_stage)
    json_text = _flow_timing_output(capsys, *arguments, "--json")
    text = _flow_timing_output(capsys, *arguments)
    execute = json.loads(json_text)["stages"]["execute"]
    assert execute["tokens_by_model"] == {
        OPUS: _model_entry(2, NOT_MEASURED, 434, NOT_MEASURED, 850),
        CODEX: _model_entry(1, 1009, 307, 503, 601),
    }
    assert (execute["tokens_in"], execute["tokens_out"]) == (NOT_MEASURED, 741)
    assert "tokens in not_measured out 741" in _stage_block(text, "execute")[0]
    for partial_sum in SUM_OF_THE_MEASURED_TURNS:
        assert partial_sum not in json_text
        assert partial_sum not in text


OPUS_USAGE = {"inputTokens": 100, "outputTokens": 50, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 20}


def test_a_stubbed_claude_turn_that_used_two_models_gives_each_model_its_own_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    claude_stdout = _claude_stdout_with_usage_of_a_second_model(OPUS, OPUS_USAGE)
    row = _row_of_a_stubbed_claude_turn(tmp_path, claude_stdout, OPUS)
    assert row["model"] == OPUS
    assert row["tokens_by_model"] == {HAIKU: _counts(2, 4, 11950, 10929), OPUS: _counts(100, 50, 0, 20)}
    assert set(row) - set(TURN_OBSERVABILITY_SCHEMA["fields"]) == set(TURN_OBSERVABILITY_SCHEMA["optional_fields"])

    entries = {HAIKU: _model_entry(1, 2, 4, 11950, 10929), OPUS: _model_entry(1, 100, 50, 0, 20)}
    log_path = tmp_path / DEFAULT_LOG_RELPATH
    plan = json.loads(_flow_timing_output(capsys, "--log", str(log_path), "--json"))["stages"]["plan"]
    assert plan["tokens_by_model"] == entries
    assert (plan["turns"], plan["tokens_in"], plan["tokens_out"]) == (1, 102, 54)
    block = _stage_block(_flow_timing_output(capsys, "--log", str(log_path)), "plan")
    assert block[1:3] == [_model_line(model, entry) for model, entry in entries.items()]


def test_a_two_model_turn_adds_each_share_to_the_other_turns_of_the_same_model_only() -> None:
    two_model_turn = {
        **_turn_row("execute", OPUS, **_counts(102, 54, 11950, 10949)),
        "tokens_by_model": {HAIKU: _counts(2, 4, 11950, 10929), OPUS: _counts(100, 50, 0, 20)},
    }
    rows = [two_model_turn, _turn_row("execute", OPUS, **_counts(1009, 503, 7001, 31))]
    execute = summarise_flow_observability(rows)["stages"]["execute"]
    assert execute["tokens_by_model"] == {
        HAIKU: _model_entry(1, 2, 4, 11950, 10929),
        OPUS: _model_entry(2, 1109, 553, 7001, 51),
    }
    assert (execute["turns"], execute["tokens_in"], execute["tokens_out"]) == (2, 1111, 557)


def test_a_model_of_a_two_model_turn_that_reports_no_cache_count_reads_not_measured_for_that_model_only() -> None:
    claude_stdout = _claude_stdout_with_usage_of_a_second_model(OPUS, {"inputTokens": 100, "outputTokens": 50})
    result = TurnResult(returncode=0, elapsed_seconds=1.0, token_usage=TokenUsage(102, 54, 11950, None, 10929))
    row = build_turn_record(SimpleNamespace(stage="plan"), result, claude_stdout, "2026-12-29T09:00:00+00:00")
    assert summarise_flow_observability([row])["stages"]["plan"]["tokens_by_model"] == {
        HAIKU: _model_entry(1, 2, 4, 11950, 10929),
        OPUS: _model_entry(1, 100, 50, NOT_MEASURED, NOT_MEASURED),
    }


HAIKU_USAGE = {"inputTokens": 2, "outputTokens": 4, "cacheReadInputTokens": 11950, "cacheCreationInputTokens": 10929}


def _claude_stdout_with_model_usage(model_usage: dict[str, Any]) -> str:
    return json.dumps({**json.loads(CLAUDE_RESULT_STDOUT), "modelUsage": model_usage})


def test_a_stubbed_claude_turn_that_reports_one_other_model_only_shows_its_tokens_under_that_model(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    row = _row_of_a_stubbed_claude_turn(tmp_path, _claude_stdout_with_model_usage({HAIKU: HAIKU_USAGE}), OPUS)
    counts = _counts(2, 4, 11950, 10929)
    assert row["model"] == OPUS
    assert {field: row[field] for field in counts} == counts
    assert row.get("tokens_by_model") == {HAIKU: counts}

    expected = _model_entry(1, 2, 4, 11950, 10929)
    log_path = tmp_path / DEFAULT_LOG_RELPATH
    plan = json.loads(_flow_timing_output(capsys, "--log", str(log_path), "--json"))["stages"]["plan"]
    assert plan["tokens_by_model"] == {HAIKU: expected}
    block = _stage_block(_flow_timing_output(capsys, "--log", str(log_path)), "plan")
    assert block[1] == _model_line(HAIKU, expected)
    assert block[2].startswith("  buckets: ")


def test_two_turns_started_with_one_model_that_report_different_models_are_never_added_up(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reported_usages = {HAIKU: HAIKU_USAGE, OPUS: OPUS_USAGE}
    rows = []
    for model, usage in reported_usages.items():
        turn_directory = tmp_path / model
        turn_directory.mkdir()
        claude_stdout = _claude_stdout_with_model_usage({model: usage})
        rows.append(_row_of_a_stubbed_claude_turn(turn_directory, claude_stdout, HAIKU))
    assert [row["model"] for row in rows] == [HAIKU, HAIKU]

    entries = {HAIKU: _model_entry(1, 2, 4, 11950, 10929), OPUS: _model_entry(1, 100, 50, 0, 20)}
    arguments = _flow_timing_arguments(tmp_path, rows, None)
    plan = json.loads(_flow_timing_output(capsys, *arguments, "--json"))["stages"]["plan"]
    assert plan["tokens_by_model"] == entries
    assert (plan["turns"], plan["tokens_in"], plan["tokens_out"]) == (2, 102, 54)
    block = _stage_block(_flow_timing_output(capsys, *arguments), "plan")
    assert block[1:3] == [_model_line(model, entry) for model, entry in entries.items()]
    assert block[3].startswith("  buckets: ")


def test_a_row_that_names_no_model_shows_its_tokens_under_the_one_reported_model() -> None:
    claude_stdout = _claude_stdout_with_model_usage({HAIKU: HAIKU_USAGE})
    decoded = decode_claude_json_output(claude_stdout)
    assert decoded is not None
    result = TurnResult(returncode=0, elapsed_seconds=1.0, token_usage=decoded.usage)
    row = build_turn_record(SimpleNamespace(stage="plan"), result, claude_stdout, "2026-12-29T09:00:00+00:00")
    assert row["model"] == NOT_MEASURED
    assert row.get("tokens_by_model") == {HAIKU: _counts(2, 4, 11950, 10929)}
    assert summarise_flow_observability([row])["stages"]["plan"]["tokens_by_model"] == {
        HAIKU: _model_entry(1, 2, 4, 11950, 10929)
    }


def test_the_one_readable_entry_of_two_reported_models_keeps_its_tokens_under_its_own_model(tmp_path: Path) -> None:
    claude_stdout = _claude_stdout_with_model_usage({HAIKU: HAIKU_USAGE, OPUS: "unreadable"})
    row = _row_of_a_stubbed_claude_turn(tmp_path, claude_stdout, OPUS)
    assert row["model"] == OPUS
    assert row.get("tokens_by_model") == {HAIKU: _counts(2, 4, 11950, 10929)}
    assert summarise_flow_observability([row])["stages"]["plan"]["tokens_by_model"] == {
        HAIKU: _model_entry(1, 2, 4, 11950, 10929)
    }


def test_one_reported_model_without_any_count_leaves_the_tokens_under_the_model_the_row_names(tmp_path: Path) -> None:
    row = _row_of_a_stubbed_claude_turn(tmp_path, _claude_stdout_with_model_usage({HAIKU: {}}), OPUS)
    assert "tokens_by_model" not in row
    assert summarise_flow_observability([row])["stages"]["plan"]["tokens_by_model"] == {
        OPUS: _model_entry(1, 2, 4, 11950, 10929)
    }


@pytest.mark.parametrize("unreadable_split", [None, {}, [HAIKU], "claude-haiku-5-5", {HAIKU: 7}])
def test_a_row_whose_split_per_model_is_unreadable_counts_under_the_model_the_row_names(
    unreadable_split: object,
) -> None:
    row = {**_turn_row("review", OPUS, **_counts(11, 12, 13, 14)), "tokens_by_model": unreadable_split}
    review = summarise_flow_observability([row])["stages"]["review"]
    assert review["tokens_by_model"] == {OPUS: _model_entry(1, 11, 12, 13, 14)}


def test_an_unreadable_entry_of_a_partly_readable_split_keeps_its_model_and_reads_not_measured() -> None:
    partly_readable_turn = {
        **_turn_row("review", OPUS, **_counts(102, 54, 11950, 10949)),
        "tokens_by_model": {HAIKU: _counts(2, 4, 11950, 10929), OPUS: 7},
    }
    rows = [_turn_row("review", OPUS, **_counts(10, 20, 30, 40)), partly_readable_turn]
    review = summarise_flow_observability(rows)["stages"]["review"]
    assert review["tokens_by_model"] == {
        OPUS: _model_entry(2, NOT_MEASURED, NOT_MEASURED, NOT_MEASURED, NOT_MEASURED),
        HAIKU: _model_entry(1, 2, 4, 11950, 10929),
    }
    assert (review["turns"], review["tokens_in"], review["tokens_out"]) == (2, 112, 74)


@pytest.mark.parametrize("unreadable_count", [NOT_MEASURED, "12", 12.0, True, -3, None])
def test_a_count_that_is_not_a_whole_number_makes_the_figure_not_measured(unreadable_count: object) -> None:
    rows = [
        _turn_row("review", OPUS, **_counts(11, 12, 13, 14)),
        {**_turn_row("review", OPUS, **_counts(21, 22, 23, 24)), "tokens_cached_read": unreadable_count},
    ]
    review = summarise_flow_observability(rows)["stages"]["review"]
    assert review["tokens_by_model"] == {OPUS: _model_entry(2, 32, 34, NOT_MEASURED, 38)}


def test_turns_that_name_no_model_are_one_group_whose_figures_are_all_not_measured() -> None:
    rows = [
        _turn_row("review", None, **_counts(11, 12, 13, 14)),
        _turn_row("review", NOT_MEASURED, **_counts(21, 22, 23, 24)),
        _turn_row("review", "", **_counts(31, 32, 33, 34)),
        _turn_row("review", OPUS, **_counts(41, 42, 43, 44)),
    ]
    review = summarise_flow_observability(rows)["stages"]["review"]
    assert review["tokens_by_model"] == {
        NOT_MEASURED: _model_entry(3, NOT_MEASURED, NOT_MEASURED, NOT_MEASURED, NOT_MEASURED),
        OPUS: _model_entry(1, 41, 42, 43, 44),
    }
    assert (review["turns"], review["tokens_in"], review["tokens_out"]) == (4, 104, 108)


OLD_ROWS = [
    _turn_row("plan", OPUS, tokens_in=120, tokens_out=40),
    _turn_row("execute", OPUS, tokens_in=310, tokens_out=50),
    _turn_row("execute", CODEX, tokens_in=720, tokens_out=60),
    _turn_row("execute", OPUS, tokens_in=330, tokens_out=70),
]
OLD_ENTRIES = {
    "plan": {OPUS: _model_entry(1, 120, 40, NOT_MEASURED, NOT_MEASURED)},
    "execute": {
        OPUS: _model_entry(2, 640, 120, NOT_MEASURED, NOT_MEASURED),
        CODEX: _model_entry(1, 720, 60, NOT_MEASURED, NOT_MEASURED),
    },
}
MIXED_ROWS = [
    _turn_row("execute", OPUS, tokens_in=310, tokens_out=50),
    _turn_row("execute", OPUS, **_counts(330, 70, 9001, 8003)),
    _turn_row("execute", CODEX, **_counts(720, 60, 5500, 0)),
    _turn_row("execute", CODEX, **_counts(740, 80, 5700, 0)),
]
MIXED_ENTRIES = {
    "execute": {
        OPUS: _model_entry(2, 640, 120, NOT_MEASURED, NOT_MEASURED),
        CODEX: _model_entry(2, 1460, 140, 11200, 0),
    },
}


@pytest.mark.parametrize("overhead_stage", [None, "execute"])
@pytest.mark.parametrize(("rows", "entries"), [(OLD_ROWS, OLD_ENTRIES), (MIXED_ROWS, MIXED_ENTRIES)])
def test_old_and_mixed_logs_are_summarised_with_missing_cache_counts_read_as_not_measured(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    rows: list[dict[str, Any]],
    entries: dict[str, dict[str, dict[str, int | str]]],
    overhead_stage: str | None,
) -> None:
    arguments = _flow_timing_arguments(tmp_path, rows, overhead_stage)
    stages = json.loads(_flow_timing_output(capsys, *arguments, "--json"))["stages"]
    assert {stage: entry["tokens_by_model"] for stage, entry in stages.items()} == entries
    assert ("outside_agent" in stages["execute"]) is (overhead_stage is not None)
    text = _flow_timing_output(capsys, *arguments)
    for stage, stage_entries in entries.items():
        block = _stage_block(text, stage)
        assert block[1 : 1 + len(stage_entries)] == [
            _model_line(model, entry) for model, entry in stage_entries.items()
        ]
    assert ("  outside_agent: total 5.0s" in text) is (overhead_stage is not None)


def test_a_stage_without_a_turn_has_the_keys_of_a_stage_with_turns_and_no_model(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = _flow_timing_arguments(tmp_path, MIXED_ROWS, "setup")
    stages = json.loads(_flow_timing_output(capsys, *arguments, "--json"))["stages"]
    assert stages["setup"]["tokens_by_model"] == {}
    assert set(stages["setup"]) - {"outside_agent"} == set(stages["execute"]) == STAGE_ENTRY_KEYS
    setup_block = _stage_block(_flow_timing_output(capsys, *arguments), "setup")
    assert [line.split(":")[0] for line in setup_block] == ["stage setup", "  buckets", "  outside_agent"]


def test_merging_no_overhead_leaves_the_token_summary_of_every_stage_unchanged() -> None:
    summary = summarise_flow_observability(MIXED_ROWS)
    assert merge_overhead_into_summary(summary, [])["stages"]["execute"]["tokens_by_model"] == MIXED_ENTRIES["execute"]
