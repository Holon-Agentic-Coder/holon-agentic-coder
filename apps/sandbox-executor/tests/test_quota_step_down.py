import ast
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sandbox_executor import quota_step_down
from sandbox_executor.preflight_cooldown import model_marker_path, read_active_model_cooldown, record_model_cooldown
from sandbox_executor.quota_park import ExhaustedRunner, QuotaStop
from sandbox_executor.quota_step_down import execution_step_down, step_down_for_quota
from sandbox_executor.runners import antigravity as antigravity_runner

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


def _report_agy_models(monkeypatch: pytest.MonkeyPatch, listing: str | None) -> None:
    monkeypatch.setattr(antigravity_runner, "_DISCOVERY_CACHE", [])
    monkeypatch.setattr(antigravity_runner, "_run_agy_models_output", lambda: listing)


@pytest.fixture(autouse=True)
def no_agy_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    _report_agy_models(monkeypatch, None)


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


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
    marker = read_active_model_cooldown("claude-agent", "claude-opus-5-5", now=NOW.timestamp())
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
    assert read_active_model_cooldown("claude-agent", "claude-opus-5-5", now=NOW.timestamp()) is not None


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
    _report_agy_models(monkeypatch, "gemini-4-neon-high   Gemini 4 Neon\ngemini-4-hydrogen-high   Gemini 4 Hydrogen\n")
    context = _Context("antigravity-agent", "gemini-4-neon")
    record = _step_down(context)
    assert record is not None
    assert context.model == "gemini-4-hydrogen"


def test_antigravity_step_down_walks_the_static_ladder_when_agy_reports_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _report_agy_models(monkeypatch, "")
    context = _Context("antigravity-agent", "gemini-4-neon")
    assert _step_down(context) is not None
    assert context.model == "gemini-4-carbon"


def test_an_account_wide_stop_never_steps_down_or_records_a_cooldown() -> None:
    context = _Context("antigravity-agent", "gemini-4-neon")
    assert _step_down(context, QuotaStop(RESET, account_wide=True)) is None
    assert context.model == "gemini-4-neon"
    assert context.lines == []
    assert read_active_model_cooldown("antigravity-agent", "gemini-4-neon", now=NOW.timestamp()) is None


def test_a_per_model_antigravity_stop_still_steps_down() -> None:
    context = _Context("antigravity-agent", "gemini-4-neon")
    assert _step_down(context, QuotaStop(RESET)) is not None
    assert context.model == "gemini-4-carbon"


def test_execution_step_down_ignores_an_account_wide_summary() -> None:
    context = _Context("antigravity-agent", "gemini-4-neon")
    row = {"summary": "Plan execution failed with exit code 1 (quota (resets 2026-12-01T05:58Z): account-wide)"}
    assert execution_step_down(context, row) is None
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


UNKNOWN_MODEL_SUMMARY = "Plan execution failed with exit code 1 (unknown model)"


def test_execution_step_down_skips_an_unknown_model_to_the_next_rung() -> None:
    context = _Context("antigravity-agent", "gemini-4-carbon")
    row = {"summary": UNKNOWN_MODEL_SUMMARY, "agent": "antigravity-agent", "model": "gemini-4-carbon"}
    record = execution_step_down(context, row)
    assert record is not None
    assert (record["exhausted_model"], record["replacement_model"]) == ("gemini-4-carbon", "gemini-4-hydrogen")
    assert (record["reset_at"], record["resume_after"]) == (None, None)
    assert context.model == "gemini-4-hydrogen"
    assert context.lines == [
        "Quota step-down: antigravity-agent / gemini-4-carbon is not recognised by the runner; "
        "continuing on gemini-4-hydrogen."
    ]
    assert read_active_model_cooldown("antigravity-agent", "gemini-4-carbon") is not None


def test_execution_step_down_returns_none_for_an_unknown_model_on_the_last_rung() -> None:
    context = _Context("antigravity-agent", "gemini-4-hydrogen")
    row = {"summary": UNKNOWN_MODEL_SUMMARY, "agent": "antigravity-agent", "model": "gemini-4-hydrogen"}
    assert execution_step_down(context, row) is None
    assert context.model == "gemini-4-hydrogen"
    assert read_active_model_cooldown("antigravity-agent", "gemini-4-hydrogen") is not None


def test_execution_step_down_ignores_an_unknown_model_of_another_runner() -> None:
    context = _Context("antigravity-agent", "gemini-4-carbon")
    row = {"summary": UNKNOWN_MODEL_SUMMARY, "agent": "claude-agent", "model": "claude-opus-5-5"}
    assert execution_step_down(context, row) is None
    assert context.model == "gemini-4-carbon"
    assert context.lines == []


def test_module_imports_only_the_standard_library_and_its_four_neighbours() -> None:
    tree = ast.parse(Path(quota_step_down.__file__).read_text())
    imported = {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    allowed_internal = {
        "sandbox_executor.model_tiers",
        "sandbox_executor.preflight_cooldown",
        "sandbox_executor.preflight_model_error",
        "sandbox_executor.quota_park",
    }
    internal = {name for name in imported if name.startswith("sandbox_executor")}
    assert internal == allowed_internal
    assert imported - internal <= {"__future__", "collections.abc", "datetime", "typing"}
