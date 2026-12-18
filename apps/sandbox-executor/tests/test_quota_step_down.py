import ast
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sandbox_executor import quota_step_down
from sandbox_executor.entrypoint import review_loop
from sandbox_executor.entrypoint.review_loop_resolver import (
    _ResolverStepDownTarget,
    _ResolverTurnAttempt,
    _run_resolver_with_step_down,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.resolver import ResolverInput, _build_resolver_container_payload
from sandbox_executor.flow.stages import touch_set_guard
from sandbox_executor.flow_limits import NO_FALLBACK_PAYLOAD_KEY, FlowLimits, active_flow_limits, flow_limits_scope
from sandbox_executor.preflight_cooldown import model_marker_path, read_active_marker, record_model_cooldown
from sandbox_executor.quota_park import ExhaustedRunner, QuotaStop, read_quota_stop
from sandbox_executor.quota_step_down import execution_step_down, step_down_for_quota
from sandbox_executor.review_failure import classify_failure, describe
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.runners import antigravity as antigravity_runner
from sandbox_executor.runners.spec import ModelCapability
from sandbox_executor.turns import TurnResult

NOW = datetime(2026, 12, 1, 4, 13, 0, tzinfo=UTC)
RESET = datetime(2026, 12, 1, 5, 58, tzinfo=UTC)
NAMED_STOP = QuotaStop(RESET)


@dataclass
class _Context:
    agent: str
    model: str
    lines: list[str] = field(default_factory=list)

    def log(self, message: str) -> None:
        self.lines.append(message)


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def agy_reports_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(antigravity_runner, "_DISCOVERY_CACHE", [()])


def _agy_reports(monkeypatch: pytest.MonkeyPatch, *bases: str) -> None:
    listed = tuple(ModelCapability("antigravity-agent", base, [], ["medium"], "Primary (Cloud/CLI)") for base in bases)
    monkeypatch.setattr(antigravity_runner, "_DISCOVERY_CACHE", [listed])


def _step_down(context: _Context, stop: QuotaStop = NAMED_STOP) -> dict | None:
    return step_down_for_quota(context, ExhaustedRunner(context.agent, context.model), stop, now=NOW)


def test_steps_from_opus_to_sonnet_and_records_the_model_cooldown(isolated_home: Path) -> None:
    context = _Context("claude-agent", "claude-opus-5-5")
    record = _step_down(context)
    assert context.model == "claude-sonnet-4-6"
    assert record == {
        "exhausted_agent": "claude-agent",
        "exhausted_model": "claude-opus-5-5",
        "reset_at": "2026-12-01T05:58:00Z",
        "resume_after": "2026-12-01T05:59:00Z",
        "replacement_model": "claude-sonnet-4-6",
        "recorded_at": "2026-12-01T04:13:00Z",
    }
    expected = isolated_home / ".holon" / "preflight-cooldown" / "claude--claude-opus-5-5.json"
    assert model_marker_path("claude-agent", "claude-opus-5-5") == str(expected)
    assert expected.exists()
    marker = read_active_marker(model_marker_path("claude-agent", "claude-opus-5-5"), now=NOW.timestamp())
    assert marker is not None
    assert marker.expires_at == pytest.approx(NOW.timestamp() + 3600.0)


def test_log_line_names_both_models_and_the_reset_hint() -> None:
    context = _Context("claude-agent", "claude-opus-5-5")
    _step_down(context)
    assert len(context.lines) == 1
    line = context.lines[0]
    assert all(
        part in line for part in ("claude-agent", "claude-opus-5-5", "claude-sonnet-4-6", "2026-12-01T05:59:00Z")
    )


def test_bare_quota_records_null_times_and_says_no_reset_was_named() -> None:
    context = _Context("claude-agent", "claude-opus-5-5")
    record = _step_down(context, QuotaStop())
    assert record is not None
    assert (record["reset_at"], record["resume_after"]) == (None, None)
    assert "no reset time was named" in context.lines[0]
    assert read_active_marker(model_marker_path("claude-agent", "claude-opus-5-5"), now=NOW.timestamp()) is not None


def test_skips_a_rung_in_active_model_cooldown() -> None:
    record_model_cooldown("claude-agent", "claude-sonnet-4-6", "quota", now=NOW.timestamp(), ttl_seconds=600.0)
    context = _Context("claude-agent", "claude-opus-5-5")
    record = _step_down(context)
    assert record is not None
    assert context.model == "claude-haiku-4-5"


def test_last_rung_returns_none_and_keeps_the_model() -> None:
    context = _Context("claude-agent", "claude-haiku-4-5")
    assert _step_down(context) is None
    assert context.model == "claude-haiku-4-5"
    assert context.lines == []
    assert os.path.exists(model_marker_path("claude-agent", "claude-haiku-4-5"))


def test_antigravity_ladder_is_walked_rung_by_rung() -> None:
    context = _Context("antigravity-agent", "gemini-4-neon")
    walked = [context.model]
    while _step_down(context) is not None:
        walked.append(context.model)
    assert walked == ["gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"]


def test_antigravity_step_down_skips_a_rung_agy_did_not_report(monkeypatch: pytest.MonkeyPatch) -> None:
    _agy_reports(monkeypatch, "gemini-4-neon", "gemini-4-hydrogen")
    context = _Context("antigravity-agent", "gemini-4-neon")
    record = _step_down(context)
    assert record is not None
    assert context.model == "gemini-4-hydrogen"


def test_antigravity_step_down_returns_none_when_no_lower_rung_was_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _agy_reports(monkeypatch, "gemini-4-neon")
    context = _Context("antigravity-agent", "gemini-4-neon")
    assert _step_down(context) is None
    assert context.model == "gemini-4-neon"


def test_another_runner_never_changes_the_context_model() -> None:
    context = _Context("antigravity-agent", "gemini-4-neon")
    runner = ExhaustedRunner("claude-agent", "claude-opus-5-5")
    assert step_down_for_quota(context, runner, NAMED_STOP, now=NOW) is None
    assert context.model == "gemini-4-neon"


def test_execution_step_down_reads_the_summary_row() -> None:
    context = _Context("claude-agent", "claude-opus-5-5")
    row = {"summary": "Plan execution failed with exit code 3 (quota (resets 2026-12-01T05:58Z))", "agent": ""}
    record = execution_step_down(context, row)
    assert record is not None
    assert record["exhausted_model"] == "claude-opus-5-5"
    assert context.model == "claude-sonnet-4-6"


@pytest.mark.parametrize("row", [None, {"summary": "Plan execution failed with exit code 1"}, {}])
def test_execution_step_down_ignores_rows_without_a_quota_stop(row: dict | None) -> None:
    context = _Context("claude-agent", "claude-opus-5-5")
    assert execution_step_down(context, row) is None
    assert context.model == "claude-opus-5-5"


def test_module_imports_only_the_standard_library_and_its_five_neighbours() -> None:
    tree = ast.parse(Path(quota_step_down.__file__).read_text())
    imported = {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    allowed_internal = {
        "sandbox_executor.flow_limits",
        "sandbox_executor.model_tiers",
        "sandbox_executor.preflight_cooldown",
        "sandbox_executor.preflight_model_error",
        "sandbox_executor.quota_park",
    }
    internal = {name for name in imported if name.startswith("sandbox_executor")}
    assert internal == allowed_internal
    assert imported - internal <= {"__future__", "collections.abc", "datetime", "re", "typing"}


UNKNOWN_MODEL_SUMMARY = "Plan execution failed with exit code 1 (unknown model)"


def _unknown_model_row(model: str, agent: str = "antigravity-agent") -> dict:
    return {"summary": UNKNOWN_MODEL_SUMMARY, "agent": agent, "model": model}


def test_unknown_model_summary_skips_to_the_next_rung_and_records_the_model() -> None:
    context = _Context("antigravity-agent", "gemini-4-carbon")
    record = execution_step_down(context, _unknown_model_row("gemini-4-carbon"))
    assert record is not None
    assert (record["exhausted_model"], record["replacement_model"]) == ("gemini-4-carbon", "gemini-4-hydrogen")
    assert (record["reset_at"], record["resume_after"]) == (None, None)
    assert context.model == "gemini-4-hydrogen"
    assert context.lines == [
        "Quota step-down: antigravity-agent / gemini-4-carbon is not recognised by the runner; "
        "continuing on gemini-4-hydrogen."
    ]
    marker = read_active_marker(model_marker_path("antigravity-agent", "gemini-4-carbon"))
    assert marker is not None


def test_unknown_model_on_the_last_rung_returns_none() -> None:
    context = _Context("antigravity-agent", "gemini-4-hydrogen")
    assert execution_step_down(context, _unknown_model_row("gemini-4-hydrogen")) is None
    assert context.model == "gemini-4-hydrogen"
    assert context.lines == []


def test_unknown_model_of_another_runner_never_changes_the_context_model() -> None:
    context = _Context("claude-agent", "claude-opus-5-5")
    assert execution_step_down(context, _unknown_model_row("gemini-4-carbon")) is None
    assert context.model == "claude-opus-5-5"


def test_account_wide_quota_does_not_step_down_or_record_a_cooldown() -> None:
    context = _Context("antigravity-agent", "gemini-4-neon")
    assert _step_down(context, QuotaStop(RESET, account_wide=True)) is None
    assert context.model == "gemini-4-neon"
    assert context.lines == []
    assert read_active_marker(model_marker_path("antigravity-agent", "gemini-4-neon"), now=NOW.timestamp()) is None


def test_account_wide_summary_row_is_left_to_the_quota_park() -> None:
    context = _Context("antigravity-agent", "gemini-4-neon")
    row = {
        "summary": "Plan execution failed with exit code 1 (quota (resets 2026-12-01T05:58Z): account-wide)",
        "agent": "antigravity-agent",
        "model": "gemini-4-neon",
    }
    assert execution_step_down(context, row) is None
    assert context.model == "gemini-4-neon"


def test_per_model_antigravity_quota_still_steps_down() -> None:
    context = _Context("antigravity-agent", "gemini-4-neon")
    assert _step_down(context) is not None
    assert context.model == "gemini-4-carbon"


@pytest.mark.parametrize(
    "stderr",
    [
        "You've hit your org's monthly spend limit. Resets Dec 7, 7pm (UTC)",
        "Your credit balance is too low to access the Anthropic API",
    ],
)
def test_classified_account_wide_quota_halts_without_stepping_down(stderr: str) -> None:
    now = datetime(2026, 12, 6, 21, 0, tzinfo=UTC)
    failure = classify_failure(TurnResult(returncode=1, stdout="", stderr=stderr), now)
    summary = f"Plan execution failed with exit code 1 ({describe(failure)})"
    row = {"summary": summary, "agent": "claude-agent", "model": "claude-opus-5-5"}
    context = _Context("claude-agent", "claude-opus-5-5")

    assert execution_step_down(context, row) is None
    stop = read_quota_stop(summary)
    assert stop is not None and stop.account_wide is True
    assert step_down_for_quota(context, ExhaustedRunner("claude-agent", "claude-opus-5-5"), stop, now=now) is None
    assert context.model == "claude-opus-5-5"
    assert context.lines == []
    assert read_active_marker(model_marker_path("claude-agent", "claude-opus-5-5"), now=now.timestamp()) is None


def test_classified_generic_rate_limit_still_steps_down() -> None:
    now = datetime(2026, 12, 6, 21, 0, tzinfo=UTC)
    failure = classify_failure(TurnResult(returncode=1, stdout="", stderr="API Error: 429 rate limit reached"), now)
    row = {
        "summary": f"Plan execution failed with exit code 1 ({describe(failure)})",
        "agent": "claude-agent",
        "model": "claude-opus-5-5",
    }
    context = _Context("claude-agent", "claude-opus-5-5")

    record = execution_step_down(context, row)
    assert record is not None
    assert context.model == "claude-sonnet-4-6"


def test_no_fallback_stops_at_the_first_quota_failure(isolated_home: Path) -> None:
    context = _Context("claude-agent", "claude-opus-5-5")
    with flow_limits_scope(FlowLimits(no_fallback=True)):
        record = _step_down(context)
    assert record is None
    assert context.model == "claude-opus-5-5"
    assert any("--no-fallback" in line for line in context.lines)
    marker = read_active_marker(model_marker_path("claude-agent", "claude-opus-5-5"), now=NOW.timestamp())
    assert marker is not None


def test_step_down_resumes_after_the_no_fallback_scope_exits(isolated_home: Path) -> None:
    with flow_limits_scope(FlowLimits(no_fallback=True)):
        assert active_flow_limits().no_fallback
    assert active_flow_limits() == FlowLimits()
    context = _Context("claude-agent", "claude-opus-5-5")
    assert _step_down(context) is not None
    assert context.model == "claude-sonnet-4-6"


def _resolver_payload(monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setattr(touch_set_guard, "_resolve_effective_touch_set", lambda *_args, **_kwargs: None)
    target = ReviewTarget(raw="b", head_branch="b", head_sha="a" * 40)
    return _build_resolver_container_payload(FlowContext(), target, 1, ResolverInput(findings=[]))


def test_resolver_payload_carries_no_fallback_only_under_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    assert NO_FALLBACK_PAYLOAD_KEY not in _resolver_payload(monkeypatch)
    with flow_limits_scope(FlowLimits(no_fallback=True)):
        assert _resolver_payload(monkeypatch)[NO_FALLBACK_PAYLOAD_KEY] is True


def test_resolver_container_reads_no_fallback_from_its_findings_file(tmp_path: Path) -> None:
    findings_file = tmp_path / "review_result.json"
    findings_file.write_text(json.dumps({"findings": [], NO_FALLBACK_PAYLOAD_KEY: True}), encoding="utf-8")
    assert review_loop._resolver_no_fallback(str(findings_file))
    findings_file.write_text(json.dumps({"findings": []}), encoding="utf-8")
    assert not review_loop._resolver_no_fallback(str(findings_file))
    assert not review_loop._resolver_no_fallback(str(tmp_path / "missing.json"))


class _QuotaStoppedTurns:
    def __init__(self) -> None:
        self.models: list[str] = []

    def __call__(self, *args: object) -> _ResolverTurnAttempt:
        agent_model = args[-1]
        assert isinstance(agent_model, tuple)
        self.models.append(agent_model[1])
        return _ResolverTurnAttempt([], "Resolver turn failed: quota", "", quota_stop=QuotaStop(RESET))


def test_resolver_with_no_fallback_parks_after_one_turn(isolated_home: Path) -> None:
    turns = _QuotaStoppedTurns()
    target = _ResolverStepDownTarget("claude-agent", "claude-opus-5-5", turns, no_fallback=True)
    attempt, park, step_downs = _run_resolver_with_step_down("/repo", "b", 1, "prompt", target)
    assert turns.models == ["claude-opus-5-5"]
    assert attempt.quota_stop == QuotaStop(RESET)
    assert park is not None and park["status"] == "parked_quota"
    assert park["exhausted_model"] == "claude-opus-5-5"
    assert step_downs == []
    assert read_active_marker(model_marker_path("claude-agent", "claude-opus-5-5")) is not None


def test_resolver_without_no_fallback_steps_down_before_parking(isolated_home: Path) -> None:
    turns = _QuotaStoppedTurns()
    target = _ResolverStepDownTarget("claude-agent", "claude-opus-5-5", turns)
    _attempt, park, step_downs = _run_resolver_with_step_down("/repo", "b", 1, "prompt", target)
    assert turns.models[:2] == ["claude-opus-5-5", "claude-sonnet-4-6"]
    assert step_downs and step_downs[0]["replacement_model"] == "claude-sonnet-4-6"
    assert park is not None
