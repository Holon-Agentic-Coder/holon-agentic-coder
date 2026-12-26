import ast
import json
import re
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import quota_park
from sandbox_executor.budgets import BudgetBreach
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.quota_park import (
    PARKED_QUOTA,
    PAYLOAD_KEY,
    ExhaustedRunner,
    QuotaStop,
    build_record,
    park_execution,
    park_plan,
    park_review,
    read_quota_stop,
    rendered_quota_cause,
    review_quota_stop,
)
from sandbox_executor.turns import TurnResult

from tests.test_provider_limits import SESSION_LIMIT

NOW = datetime(2026, 11, 27, 8, 44, 37, tzinfo=UTC)
NAMED_QUOTA = "error: 429 rate limit reached, try again in 1h45m23s."
ACCOUNT_WIDE_QUOTA = "error: Individual quota reached\nAGY_ERROR: RESOURCE_EXHAUSTED (code 429)\nResets in 1h45m23s."
RESET = datetime(2026, 11, 27, 10, 30, tzinfo=UTC)
BARE_QUOTA = "API Error: 429 rate limit reached"
SECONDS_FORMAT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
RECORD_KEYS = ["status", "stage", "exhausted_agent", "exhausted_model", "reset_at", "resume_after", "recorded_at"]
RECORDED_AT = "2026-11-27T08:45:00Z"
RUNNER = ExhaustedRunner("claude-agent", "claude-fable-5-2")


_turn = partial(TurnResult, 3)


def test_quota_turn_with_named_reset_renders_the_reset() -> None:
    assert rendered_quota_cause(_turn(stderr=NAMED_QUOTA), NOW) == "quota (resets 2026-11-27T10:30Z)"


def test_individual_quota_renders_the_account_wide_marker_after_the_reset() -> None:
    cause = rendered_quota_cause(_turn(stderr=ACCOUNT_WIDE_QUOTA), NOW)
    assert cause == "quota (resets 2026-11-27T10:30Z): account-wide"


def test_quota_turn_without_reset_renders_bare_quota() -> None:
    assert rendered_quota_cause(_turn(stderr=BARE_QUOTA), NOW) == "quota"


@pytest.mark.parametrize(
    "turn",
    [
        _turn(stderr="Invalid API key · Please run /login"),
        _turn(stderr="Traceback: something broke"),
        _turn(stderr=NAMED_QUOTA, breach=BudgetBreach("execute", "turn", 60.0, 61.0)),
        _turn(),
    ],
)
def test_non_quota_turns_render_nothing(turn: TurnResult) -> None:
    assert rendered_quota_cause(turn, NOW) is None


@pytest.mark.parametrize(
    "template",
    ["Plan execution failed with exit code 3 ({cause})", "the reviewer exited with code 3 ({cause}: error: quota"],
)
@pytest.mark.parametrize("message", [NAMED_QUOTA, BARE_QUOTA])
def test_rendered_cause_reads_back_to_the_classified_reset(template: str, message: str) -> None:
    cause = rendered_quota_cause(_turn(stderr=message), NOW)
    stop = read_quota_stop(template.format(cause=cause))
    expected = datetime(2026, 11, 27, 10, 30, tzinfo=UTC) if message == NAMED_QUOTA else None
    assert stop == QuotaStop(expected)


@pytest.mark.parametrize(
    ("text", "reset_at"),
    [
        ("exited with code 3 (quota (resets 2026-11-27T10:30Z))", datetime(2026, 11, 27, 10, 30, tzinfo=UTC)),
        ("exited with code 3 (quota (resets 2026-11-27T10:30Z): error", datetime(2026, 11, 27, 10, 30, tzinfo=UTC)),
        ("exited with code 3 (quota)", None),
        ("exited with code 3 (quota: error: limit", None),
        ("exited with code -9 (quota)", None),
        ("exited with code 3 (quota (resets 2026-13-45T10:30Z))", None),
    ],
)
def test_engine_forms_are_read(text: str, reset_at: datetime | None) -> None:
    assert read_quota_stop(text) == QuotaStop(reset_at)


@pytest.mark.parametrize(
    ("text", "reset_at"),
    [
        ("exited with code 1 (quota (resets 2026-11-27T10:30Z): account-wide)", RESET),
        ("the reviewer exited with code 1 (quota (resets 2026-11-27T10:30Z): account-wide: error: quota", RESET),
        ("exited with code 1 (quota: account-wide)", None),
    ],
)
def test_account_wide_forms_are_read_with_their_reset(text: str, reset_at: datetime | None) -> None:
    assert read_quota_stop(text) == QuotaStop(reset_at, account_wide=True)


@pytest.mark.parametrize(
    "template",
    ["Plan execution failed with exit code 3 ({cause})", "the reviewer exited with code 3 ({cause}: error: quota"],
)
def test_account_wide_cause_reads_back_as_account_wide(template: str) -> None:
    cause = rendered_quota_cause(_turn(stderr=ACCOUNT_WIDE_QUOTA), NOW)
    assert read_quota_stop(template.format(cause=cause)) == QuotaStop(RESET, account_wide=True)


@pytest.mark.parametrize(
    "text",
    [
        "exited with code 1 (timeout)",
        "exited with code 1 (authentication: bad key)",
        "exited with code 3 (quotas)",
        "Individual quota reached ... Resets in 1h45m23s.",
        "",
        None,
        42,
    ],
)
def test_other_texts_are_not_read(text: object) -> None:
    assert read_quota_stop(text) is None


def test_record_with_named_reset_crossing_midnight() -> None:
    stop = QuotaStop(datetime(2026, 11, 27, 23, 59, tzinfo=UTC))
    record = build_record("execute", RUNNER, stop, RECORDED_AT)
    assert record == {
        "status": "parked_quota",
        "stage": "execute",
        "exhausted_agent": "claude-agent",
        "exhausted_model": "claude-fable-5-2",
        "reset_at": "2026-11-27T23:59:00Z",
        "resume_after": "2026-11-28T00:00:00Z",
        "recorded_at": RECORDED_AT,
    }
    assert list(record) == RECORD_KEYS
    assert all(SECONDS_FORMAT.fullmatch(record[key]) for key in ("reset_at", "resume_after", "recorded_at"))


def test_record_without_reset_has_null_times() -> None:
    record = build_record("review", RUNNER, QuotaStop(), RECORDED_AT)
    assert list(record) == RECORD_KEYS
    assert record["reset_at"] is None
    assert record["resume_after"] is None


def test_stage_names_match_the_flow_stages() -> None:
    assert FlowStage.EXECUTE.value == quota_park.EXECUTE_STAGE
    assert FlowStage.REVIEW.value == quota_park.REVIEW_STAGE
    assert FlowStage.PLAN.value == quota_park.PLAN_STAGE


def test_park_plan_records_the_planner_runner_and_logs_once() -> None:
    payload: dict[str, Any] = {"plan_id": None}
    logs: list[str] = []
    park_plan(payload, RUNNER, QuotaStop(datetime(2026, 11, 27, 10, 30, tzinfo=UTC)), RECORDED_AT, logs.append)
    assert payload[PAYLOAD_KEY] == {
        "status": PARKED_QUOTA,
        "stage": "plan",
        "exhausted_agent": "claude-agent",
        "exhausted_model": "claude-fable-5-2",
        "reset_at": "2026-11-27T10:30:00Z",
        "resume_after": "2026-11-27T10:31:00Z",
        "recorded_at": RECORDED_AT,
    }
    assert len(logs) == 1
    assert PARKED_QUOTA in logs[0]


def test_park_plan_with_bare_quota_records_null_times() -> None:
    payload: dict[str, Any] = {}
    park_plan(payload, RUNNER, QuotaStop(), RECORDED_AT, lambda _line: None)
    assert payload[PAYLOAD_KEY]["reset_at"] is None
    assert payload[PAYLOAD_KEY]["resume_after"] is None


def _quota_row(**fields: Any) -> dict[str, Any]:
    return {"summary": "Plan execution failed with exit code 3 (quota (resets 2026-11-27T10:30Z))", **fields}


def test_park_execution_records_the_row_runner_and_logs_once() -> None:
    payload: dict[str, Any] = {"exit_code": 0}
    logs: list[str] = []
    park_execution(payload, _quota_row(agent="codex-agent", model="gpt-9"), RUNNER, RECORDED_AT, logs.append)
    record = payload[PAYLOAD_KEY]
    assert record["exhausted_agent"] == "codex-agent"
    assert record["exhausted_model"] == "gpt-9"
    assert record["reset_at"] == "2026-11-27T10:30:00Z"
    assert record["resume_after"] == "2026-11-27T10:31:00Z"
    assert payload["exit_code"] == 0
    assert len(logs) == 1
    assert all(part in logs[0] for part in (PARKED_QUOTA, "codex-agent", "gpt-9", "2026-11-27T10:31:00Z"))


def test_park_execution_falls_back_to_the_context_runner() -> None:
    payload: dict[str, Any] = {}
    park_execution(payload, _quota_row(agent="", model=None), RUNNER, RECORDED_AT, lambda _line: None)
    assert payload[PAYLOAD_KEY]["exhausted_agent"] == RUNNER.agent
    assert payload[PAYLOAD_KEY]["exhausted_model"] == RUNNER.model


@pytest.mark.parametrize(
    "row", [None, {"summary": "Plan execution failed with exit code 3"}, {"agent": "claude-agent"}]
)
def test_park_execution_leaves_payload_without_quota_cause(row: dict[str, Any] | None) -> None:
    payload: dict[str, Any] = {}
    logs: list[str] = []
    park_execution(payload, row, RUNNER, RECORDED_AT, logs.append)
    assert payload == {}
    assert logs == []


def test_park_execution_on_an_account_wide_summary_records_the_reset() -> None:
    payload: dict[str, Any] = {}
    row = {
        "summary": "Plan execution failed with exit code 1 (quota (resets 2026-11-27T10:30Z): account-wide)",
        "agent": "antigravity-agent",
        "model": "gemini-4-neon",
    }
    park_execution(payload, row, RUNNER, RECORDED_AT, lambda _line: None)
    record = payload[PAYLOAD_KEY]
    assert list(record) == RECORD_KEYS
    assert (record["exhausted_model"], record["reset_at"], record["resume_after"]) == (
        "gemini-4-neon",
        "2026-11-27T10:30:00Z",
        "2026-11-27T10:31:00Z",
    )


def test_a_session_limit_with_a_zoned_reset_renders_reads_back_and_parks_account_wide() -> None:
    # why: at NOW it is 7:44pm in Melbourne, so the next 5:40pm there is on the following day, 06:40 UTC.
    cause = rendered_quota_cause(_turn(stderr=SESSION_LIMIT), NOW)
    assert cause == "quota (resets 2026-11-28T06:40Z): account-wide"

    stop = read_quota_stop(f"Plan execution failed with exit code 3 ({cause})")
    assert stop == QuotaStop(datetime(2026, 11, 28, 6, 40, tzinfo=UTC), account_wide=True)

    payload: dict[str, Any] = {}
    logs: list[str] = []
    park_plan(payload, RUNNER, stop, RECORDED_AT, logs.append)
    record = payload[PAYLOAD_KEY]
    assert (record["status"], record["reset_at"], record["resume_after"]) == (
        PARKED_QUOTA,
        "2026-11-28T06:40:00Z",
        "2026-11-28T06:41:00Z",
    )
    assert logs == [
        "Stage plan parked_quota: claude-agent / claude-fable-5-2 is out of quota; resume after 2026-11-28T06:41:00Z."
    ]


def _reviewer(agent: str, reason: str) -> dict[str, Any]:
    return {"agent": agent, "model": f"{agent}-model", "status": "failed", "failure_reason": reason}


def _quota_reason(reset: str | None) -> str:
    cause = f"quota (resets {reset})" if reset else "quota"
    return f"the reviewer exited with code 3 ({cause}: error: quota reached"


def test_park_review_takes_the_latest_named_reset() -> None:
    payload: dict[str, Any] = {}
    reviewers = [
        _reviewer("early", _quota_reason("2026-11-27T10:30Z")),
        _reviewer("unnamed", _quota_reason(None)),
        _reviewer("late", _quota_reason("2026-11-27T12:05Z")),
        _reviewer("other", "the reviewer exited with code 1 (other: boom"),
    ]
    park_review(payload, reviewers, RECORDED_AT, lambda _line: None)
    record = payload[PAYLOAD_KEY]
    assert (record["stage"], record["exhausted_agent"], record["exhausted_model"]) == ("review", "late", "late-model")
    assert record["reset_at"] == "2026-11-27T12:05:00Z"
    assert record["resume_after"] == "2026-11-27T12:06:00Z"


def test_park_review_records_nulls_with_the_first_unnamed_reviewer() -> None:
    payload: dict[str, Any] = {}
    logs: list[str] = []
    reviewers = [_reviewer("first", _quota_reason(None)), _reviewer("second", _quota_reason(None))]
    park_review(payload, reviewers, RECORDED_AT, logs.append)
    assert payload[PAYLOAD_KEY]["exhausted_agent"] == "first"
    assert payload[PAYLOAD_KEY]["reset_at"] is None
    assert payload[PAYLOAD_KEY]["resume_after"] is None
    assert len(logs) == 1
    assert "no reset time was named" in logs[0]


def test_park_review_ignores_reviewers_without_quota_reason() -> None:
    payload: dict[str, Any] = {"pr": None}
    reviewers = [_reviewer("a", "the reviewer exited with code 1 (timeout)"), {"agent": "b", "status": "changes"}]
    park_review(payload, reviewers, RECORDED_AT, lambda _line: None)
    assert payload == {"pr": None}


def test_review_quota_stop_finds_nothing_without_a_quota_reviewer() -> None:
    assert review_quota_stop([_reviewer("a", "the reviewer exited with code 1 (timeout)")]) is None
    assert review_quota_stop([]) is None


def test_review_quota_stop_picks_the_latest_named_reset() -> None:
    reviewers = [
        _reviewer("early", _quota_reason("2026-11-27T10:30Z")),
        _reviewer("late", _quota_reason("2026-11-27T12:05Z")),
    ]
    found = review_quota_stop(reviewers)
    assert found is not None
    reviewer, stop = found
    assert reviewer["agent"] == "late"
    assert stop.reset_at == datetime(2026, 11, 27, 12, 5, tzinfo=UTC)


def test_record_survives_a_checkpoint_round_trip(tmp_path: Path) -> None:
    ctx = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "quota-park"}, token_reduce=False)
    ctx.stage_results["intent"] = StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)
    ctx.stage_results["plan"] = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
    payload: dict[str, Any] = {"exit_code": 0}
    park_execution(payload, _quota_row(), RUNNER, RECORDED_AT, ctx.log)
    ctx.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload=payload, error="Execute stage failed"
    )
    path = save_checkpoint(ctx, str(tmp_path / "checkpoint.json"))
    on_disk = json.loads(Path(path).read_text())
    loaded = load_checkpoint(path)
    assert on_disk["context"]["stage_results"]["execute"]["payload"][PAYLOAD_KEY] == payload[PAYLOAD_KEY]
    assert loaded.context.stage_results["execute"].payload[PAYLOAD_KEY] == payload[PAYLOAD_KEY]
    assert loaded.current_stage is FlowStage.EXECUTE


def test_module_imports_no_flow_cli_or_entrypoint_package() -> None:
    tree = ast.parse(Path(quota_park.__file__).read_text())
    imported = [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    imported += [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    forbidden = ("sandbox_executor.flow", "sandbox_executor.cli", "sandbox_executor.entrypoint")
    assert not [name for name in imported if name.startswith(forbidden)]
