from __future__ import annotations

import argparse
import json
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli, preflight_cooldown
from sandbox_executor.cli import build_parser
from sandbox_executor.cli import preflight as cli_preflight
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.cli.commands._flow_resume import resolve_resumed_runner
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow_limits import LIMIT_WAIT_MAX_SECONDS_ENV
from sandbox_executor.intent_refresh import SELF_EXPLAINING_SENTENCE
from sandbox_executor.model_tiers import fallback_ladder, next_fallback_model
from sandbox_executor.preflight import PreflightResult, PreflightStatus
from sandbox_executor.preflight_cooldown import (
    marker_path,
    model_marker_path,
    read_active_marker,
    record_cooldown,
    record_model_cooldown,
)

from tests.flow.sleep_patch import scoped_sleep_patch
from tests.test_provider_limits import FABLE_LIMIT, SESSION_LIMIT

FABLE = "claude-fable-5-2"
OPUS_5_6 = "claude-opus-5-6"
OPUS_5_5 = "claude-opus-5-5"
SONNET = "claude-sonnet-4-6"
HAIKU = "claude-haiku-4-5"
PER_MODEL_QUOTA = "You have reached the usage limit for this model. Switch to another model to continue."
UNSCOPED_QUOTA = "You've hit your usage limit."
ACCOUNT_WIDE_QUOTA = "Your credit balance is too low to access the API."
STEP_DOWN_PREFIX = "Quota step-down:"
COOLDOWN_SECONDS = 1800
REFUSAL_LINE = "Aborting before any branch, checkpoint or ledger write."
STEP_DOWN_MODULE = "sandbox_executor.cli.commands._flow_model_step_down"
TWO_DAYS_IN_SECONDS = 2 * 86400
# why: the day daylight saving ends in the zone of the message has 25 hours, and the wait is read off the real clock.
THE_LONGEST_DAY_AND_THE_RESUME_MARGIN = 25 * 3600 + 60
ACCOUNT_WAIT_LINE = re.compile(
    rf"Account limit: claude / (\S+) is stopped by a limit that covers the whole account; waiting (\d+)s until "
    rf"(\S+Z) \({LIMIT_WAIT_MAX_SECONDS_ENV}=(\d+)\), then probing the same model again\."
)


class _FakeProbe:
    def __init__(self, quota_answers: dict[str, str]) -> None:
        self.quota_answers = quota_answers
        self.probed_models: list[str] = []

    def __call__(self, agent: str, model: str, *, timeout: float | None = None) -> PreflightResult:
        self.probed_models.append(model)
        answer = self.quota_answers.get(model)
        if answer is None:
            result = PreflightResult(PreflightStatus.OK, agent, model, "image", 0, "", "")
        else:
            result = PreflightResult(PreflightStatus.QUOTA_EXHAUSTED, agent, model, "image", 1, answer, "")
        # why: the real probe files its own answer as a cooldown before the gate sees the result.
        preflight_cooldown.sync_cooldown_for_result(result)
        return result


class _StubbedFlow:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.monkeypatch = monkeypatch
        self.tmp_path = tmp_path
        self.pipeline_contexts: list[FlowContext] = []
        self.probe = _FakeProbe({})

    def answer_quota(self, **quota_answers_by_model: str) -> None:
        self.probe.quota_answers = {model.replace("_", "-"): text for model, text in quota_answers_by_model.items()}

    def run(self, agent: str, model: str, *flags: str, resumed: FlowContext | None = None) -> SystemExit:
        intent_file = self.tmp_path / "intent.json"
        intent_data = {
            "slug": "step-down-flow",
            "goal": f"Greet by name. {SELF_EXPLAINING_SENTENCE}",
            "target_branch": "main",
            "scope": ["src/pkg/core.py"],
        }
        intent_file.write_text(json.dumps(intent_data), encoding="utf-8")
        patch = self.monkeypatch.setattr
        patch(flow_command, "_resolve_checkpoint_and_intent", lambda args: (resumed, intent_data, agent, model))
        patch(flow_command, "_check_skip_push", lambda args, context: None)
        patch(flow_command, "ensure_flow_worktree", lambda args, context, intent_data: None)
        patch(flow_command, "redirect_default_branch_target", lambda args, context, intent_data: None)
        patch(flow_command, "_report_flow_summary", lambda *args: None)
        patch(cli, "run_flow_pipeline", self._record_pipeline_context)
        patch("sandbox_executor.cli.preflight.run_preflight_probe", self.probe)
        argv = ["flow", str(intent_file), "--target-worktree", str(self.tmp_path)]
        args = build_parser().parse_args([*argv, "--lease-dir", str(self.tmp_path / "leases"), *flags])
        with pytest.raises(SystemExit) as exited:
            flow_command.run(args)
        return exited.value

    def _record_pipeline_context(self, *, context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        self.pipeline_contexts.append(context)
        return context.to_dict()

    def step_down_lines(self) -> list[str]:
        [context] = self.pipeline_contexts
        return [line for line in context.logs if STEP_DOWN_PREFIX in line]


@pytest.fixture
def flow(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_cooldown_and_discovery: Path) -> _StubbedFlow:
    monkeypatch.delenv("HOLON_SKIP_PREFLIGHT")
    return _StubbedFlow(monkeypatch, tmp_path)


@pytest.fixture
def launch_sleeps() -> Iterator[list[float]]:
    sleeps: list[float] = []
    with scoped_sleep_patch(STEP_DOWN_MODULE, sleep=sleeps.append):
        yield sleeps


def _assert_refused_without_a_step_down(
    exited: SystemExit, flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]
) -> None:
    stderr = capsys.readouterr().err
    assert isinstance(exited, CliRefusal)
    assert exited.exit_code == 1
    assert flow.pipeline_contexts == []
    assert REFUSAL_LINE in stderr
    assert STEP_DOWN_PREFIX not in stderr
    assert cli_preflight._quota_replacement_chooser.get() is None


def test_a_launch_on_fable_in_cooldown_runs_every_later_stage_on_opus_5_6(
    flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]
) -> None:
    record_model_cooldown("claude", FABLE, "quota", ttl_seconds=COOLDOWN_SECONDS)
    fable_marker_file = Path(model_marker_path("claude", FABLE))
    recorded_cooldown = fable_marker_file.read_bytes()
    flow.run("claude", FABLE)
    [context] = flow.pipeline_contexts
    assert (context.agent, context.model) == ("claude", OPUS_5_6)
    assert fable_marker_file.read_bytes() == recorded_cooldown
    [line] = flow.step_down_lines()
    assert line.endswith(
        f"{STEP_DOWN_PREFIX} claude / {FABLE} is out of quota (no reset time was named); continuing on {OPUS_5_6}."
    )
    assert flow.probe.probed_models == [OPUS_5_6]
    stderr = capsys.readouterr().err
    assert f"{STEP_DOWN_PREFIX} claude / {FABLE} is out of quota" in stderr
    assert REFUSAL_LINE not in stderr


def test_a_per_model_quota_answer_from_the_probe_steps_the_launch_down(flow: _StubbedFlow) -> None:
    flow.answer_quota(claude_fable_5_2=PER_MODEL_QUOTA)
    flow.run("claude", FABLE)
    [context] = flow.pipeline_contexts
    assert context.model == OPUS_5_6
    assert flow.probe.probed_models == [FABLE, OPUS_5_6]
    [line] = flow.step_down_lines()
    assert FABLE in line
    assert line.endswith(f"continuing on {OPUS_5_6}.")
    fable_marker = read_active_marker(model_marker_path("claude", FABLE))
    assert fable_marker is not None
    assert fable_marker.model == FABLE
    assert read_active_marker(marker_path("claude")) is None


def test_a_fable_limit_answer_from_the_probe_continues_on_opus_5_6_and_logs_the_step_down(
    flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]
) -> None:
    flow.answer_quota(claude_fable_5_2=FABLE_LIMIT)
    flow.run("claude", FABLE)
    [context] = flow.pipeline_contexts
    assert (context.agent, context.model) == ("claude", OPUS_5_6)
    assert flow.probe.probed_models == [FABLE, OPUS_5_6]
    [line] = flow.step_down_lines()
    assert line.endswith(
        f"{STEP_DOWN_PREFIX} claude / {FABLE} is out of quota (no reset time was named); continuing on {OPUS_5_6}."
    )
    assert read_active_marker(model_marker_path("claude", FABLE)) is not None
    assert read_active_marker(marker_path("claude")) is None
    assert REFUSAL_LINE not in capsys.readouterr().err


def test_a_session_limit_answer_refuses_without_probing_another_rung_and_prints_the_reset(
    flow: _StubbedFlow, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(LIMIT_WAIT_MAX_SECONDS_ENV, "0")
    flow.answer_quota(claude_fable_5_2=SESSION_LIMIT)
    exited = flow.run("claude", FABLE)
    stderr = capsys.readouterr().err
    assert isinstance(exited, CliRefusal)
    assert flow.pipeline_contexts == []
    assert flow.probe.probed_models == [FABLE]
    assert STEP_DOWN_PREFIX not in stderr
    assert REFUSAL_LINE in stderr
    assert re.search(rf"Quota exhausted: agent claude model {FABLE} resets at \S+Z; resume after \S+Z\.", stderr)
    assert read_active_marker(marker_path("claude")) is not None
    assert read_active_marker(model_marker_path("claude", FABLE)) is None


def test_a_session_limit_resetting_inside_the_window_waits_once_and_launches_on_the_same_model(
    flow: _StubbedFlow, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(LIMIT_WAIT_MAX_SECONDS_ENV, str(TWO_DAYS_IN_SECONDS))
    flow.answer_quota(claude_fable_5_2=SESSION_LIMIT)
    sleeps: list[float] = []

    def the_limit_resets_during_the_wait(seconds: float) -> None:
        sleeps.append(seconds)
        flow.answer_quota()

    with scoped_sleep_patch(STEP_DOWN_MODULE, sleep=the_limit_resets_during_the_wait):
        flow.run("claude", FABLE)

    [context] = flow.pipeline_contexts
    assert (context.agent, context.model) == ("claude", FABLE)
    assert flow.probe.probed_models == [FABLE, FABLE]
    assert flow.step_down_lines() == []
    [slept_seconds] = sleeps
    assert 0 < slept_seconds <= THE_LONGEST_DAY_AND_THE_RESUME_MARGIN
    stderr = capsys.readouterr().err
    # why: standard error may carry the line twice, once printed by the launch and once by a log handler.
    [(waited_model, logged_seconds, _resume_after, logged_window)] = set(ACCOUNT_WAIT_LINE.findall(stderr))
    assert (waited_model, int(logged_window)) == (FABLE, TWO_DAYS_IN_SECONDS)
    assert int(logged_seconds) == round(slept_seconds)
    assert len([line for line in context.logs if ACCOUNT_WAIT_LINE.search(line)]) == 1
    assert REFUSAL_LINE not in stderr
    assert read_active_marker(marker_path("claude")) is None
    assert read_active_marker(model_marker_path("claude", FABLE)) is None


def test_the_same_session_limit_after_the_wait_refuses_without_a_second_wait(
    flow: _StubbedFlow,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    launch_sleeps: list[float],
) -> None:
    monkeypatch.setenv(LIMIT_WAIT_MAX_SECONDS_ENV, str(TWO_DAYS_IN_SECONDS))
    flow.answer_quota(claude_fable_5_2=SESSION_LIMIT)
    exited = flow.run("claude", FABLE)
    stderr = capsys.readouterr().err
    assert isinstance(exited, CliRefusal)
    assert flow.pipeline_contexts == []
    assert flow.probe.probed_models == [FABLE, FABLE]
    assert len(launch_sleeps) == 1
    assert len(set(ACCOUNT_WAIT_LINE.findall(stderr))) == 1
    assert STEP_DOWN_PREFIX not in stderr
    assert REFUSAL_LINE in stderr
    assert re.search(rf"Quota exhausted: agent claude model {FABLE} resets at \S+Z; resume after \S+Z\.", stderr)
    assert read_active_marker(marker_path("claude")) is not None


def test_a_recorded_account_cooldown_naming_a_reset_inside_the_window_waits_and_probes_the_same_model(
    flow: _StubbedFlow, monkeypatch: pytest.MonkeyPatch, launch_sleeps: list[float]
) -> None:
    monkeypatch.setenv(LIMIT_WAIT_MAX_SECONDS_ENV, str(TWO_DAYS_IN_SECONDS))
    record_cooldown("claude", FABLE, SESSION_LIMIT, ttl_seconds=COOLDOWN_SECONDS)
    flow.run("claude", FABLE)
    [context] = flow.pipeline_contexts
    assert context.model == FABLE
    assert flow.probe.probed_models == [FABLE]
    assert flow.step_down_lines() == []
    assert len(launch_sleeps) == 1
    assert read_active_marker(marker_path("claude")) is None


def test_a_session_limit_resetting_beyond_the_window_refuses_without_sleeping(
    flow: _StubbedFlow,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    launch_sleeps: list[float],
) -> None:
    monkeypatch.setenv(LIMIT_WAIT_MAX_SECONDS_ENV, "0")
    flow.answer_quota(claude_fable_5_2=SESSION_LIMIT)
    exited = flow.run("claude", FABLE)
    _assert_refused_without_a_step_down(exited, flow, capsys)
    assert flow.probe.probed_models == [FABLE]
    assert launch_sleeps == []


def test_an_account_limit_naming_no_reset_refuses_without_sleeping(
    flow: _StubbedFlow,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    launch_sleeps: list[float],
) -> None:
    monkeypatch.setenv(LIMIT_WAIT_MAX_SECONDS_ENV, str(TWO_DAYS_IN_SECONDS))
    flow.answer_quota(claude_fable_5_2=ACCOUNT_WIDE_QUOTA)
    exited = flow.run("claude", FABLE)
    stderr = capsys.readouterr().err
    assert isinstance(exited, CliRefusal)
    assert flow.pipeline_contexts == []
    assert flow.probe.probed_models == [FABLE]
    assert launch_sleeps == []
    assert f"Quota exhausted: agent claude model {FABLE}; no reset time was named." in stderr
    assert REFUSAL_LINE in stderr


def test_no_fallback_never_waits_for_an_account_reset(
    flow: _StubbedFlow,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    launch_sleeps: list[float],
) -> None:
    monkeypatch.setenv(LIMIT_WAIT_MAX_SECONDS_ENV, str(TWO_DAYS_IN_SECONDS))
    flow.answer_quota(claude_fable_5_2=SESSION_LIMIT)
    exited = flow.run("claude", FABLE, "--no-fallback")
    _assert_refused_without_a_step_down(exited, flow, capsys)
    assert flow.probe.probed_models == [FABLE]
    assert launch_sleeps == []


def test_a_quota_answer_without_per_model_wording_steps_down_and_leaves_no_provider_cooldown(
    flow: _StubbedFlow,
) -> None:
    flow.answer_quota(claude_fable_5_2=UNSCOPED_QUOTA)
    flow.run("claude", FABLE)
    [context] = flow.pipeline_contexts
    assert context.model == OPUS_5_6
    assert flow.probe.probed_models == [FABLE, OPUS_5_6]
    assert len(flow.step_down_lines()) == 1
    assert read_active_marker(model_marker_path("claude", FABLE)) is not None
    assert read_active_marker(marker_path("claude")) is None


def test_a_quota_answer_without_per_model_wording_on_every_rung_refuses_with_a_provider_cooldown(
    flow: _StubbedFlow,
) -> None:
    flow.answer_quota(
        claude_fable_5_2=UNSCOPED_QUOTA,
        claude_opus_5_6=UNSCOPED_QUOTA,
        claude_opus_5_5=UNSCOPED_QUOTA,
        claude_sonnet_4_6=UNSCOPED_QUOTA,
        claude_haiku_4_5=UNSCOPED_QUOTA,
    )
    exited = flow.run("claude", FABLE)
    assert isinstance(exited, CliRefusal)
    assert flow.pipeline_contexts == []
    assert flow.probe.probed_models == [FABLE, OPUS_5_6, OPUS_5_5, SONNET, HAIKU]
    provider_marker = read_active_marker(marker_path("claude"))
    assert provider_marker is not None
    assert provider_marker.model == HAIKU


def test_a_resume_on_fable_in_cooldown_continues_on_opus_5_6(flow: _StubbedFlow) -> None:
    record_model_cooldown("claude", FABLE, "quota", ttl_seconds=COOLDOWN_SECONDS)
    checkpointed = FlowContext(intent_data={"slug": "step-down-flow"}, agent="claude", model=FABLE)
    flow.run("claude", FABLE, resumed=checkpointed)
    [context] = flow.pipeline_contexts
    assert context is checkpointed
    assert context.model == OPUS_5_6
    [line] = flow.step_down_lines()
    assert FABLE in line
    assert line.endswith(f"continuing on {OPUS_5_6}.")
    assert flow.probe.probed_models == [OPUS_5_6]


def test_a_launch_on_opus_5_6_out_of_quota_continues_on_opus_5_5(flow: _StubbedFlow) -> None:
    flow.answer_quota(claude_opus_5_6=PER_MODEL_QUOTA)
    flow.run("claude", OPUS_5_6)
    [context] = flow.pipeline_contexts
    assert context.model == OPUS_5_5
    [line] = flow.step_down_lines()
    assert OPUS_5_6 in line
    assert line.endswith(f"continuing on {OPUS_5_5}.")
    assert flow.probe.probed_models == [OPUS_5_6, OPUS_5_5]


def test_two_exhausted_rungs_step_the_launch_down_twice_in_ladder_order(flow: _StubbedFlow) -> None:
    record_model_cooldown("claude", FABLE, "quota", ttl_seconds=COOLDOWN_SECONDS)
    flow.answer_quota(claude_opus_5_6=PER_MODEL_QUOTA)
    flow.run("claude", FABLE)
    [context] = flow.pipeline_contexts
    assert context.model == OPUS_5_5
    first, second = flow.step_down_lines()
    assert f"claude / {FABLE} is out of quota" in first
    assert first.endswith(f"continuing on {OPUS_5_6}.")
    assert f"claude / {OPUS_5_6} is out of quota" in second
    assert second.endswith(f"continuing on {OPUS_5_5}.")
    assert flow.probe.probed_models == [OPUS_5_6, OPUS_5_5]


def test_a_rung_in_cooldown_is_skipped_without_a_probe(flow: _StubbedFlow) -> None:
    record_model_cooldown("claude", FABLE, "quota", ttl_seconds=COOLDOWN_SECONDS)
    record_model_cooldown("claude", OPUS_5_6, "quota", ttl_seconds=COOLDOWN_SECONDS)
    flow.run("claude", FABLE)
    [context] = flow.pipeline_contexts
    assert context.model == OPUS_5_5
    [line] = flow.step_down_lines()
    assert line.endswith(f"continuing on {OPUS_5_5}.")
    assert flow.probe.probed_models == [OPUS_5_5]


def test_an_active_provider_wide_cooldown_still_refuses(flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]) -> None:
    record_cooldown("claude", FABLE, UNSCOPED_QUOTA, ttl_seconds=COOLDOWN_SECONDS)
    exited = flow.run("claude", FABLE)
    _assert_refused_without_a_step_down(exited, flow, capsys)
    assert flow.probe.probed_models == []
    assert read_active_marker(marker_path("claude")) is not None


def test_an_account_wide_quota_answer_still_refuses(flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]) -> None:
    flow.answer_quota(claude_fable_5_2=ACCOUNT_WIDE_QUOTA)
    exited = flow.run("claude", FABLE)
    _assert_refused_without_a_step_down(exited, flow, capsys)
    assert flow.probe.probed_models == [FABLE]
    assert read_active_marker(marker_path("claude")) is not None
    assert read_active_marker(model_marker_path("claude", FABLE)) is None


def test_no_fallback_still_refuses_a_model_in_cooldown(flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]) -> None:
    record_model_cooldown("claude", FABLE, "quota", ttl_seconds=COOLDOWN_SECONDS)
    exited = flow.run("claude", FABLE, "--no-fallback")
    _assert_refused_without_a_step_down(exited, flow, capsys)
    assert flow.probe.probed_models == []


def test_no_fallback_still_refuses_a_quota_answer_from_the_probe(
    flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]
) -> None:
    flow.answer_quota(claude_fable_5_2=PER_MODEL_QUOTA)
    exited = flow.run("claude", FABLE, "--no-fallback")
    _assert_refused_without_a_step_down(exited, flow, capsys)
    assert flow.probe.probed_models == [FABLE]


def test_a_runner_without_a_ladder_still_refuses(flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]) -> None:
    codex_model = "gpt-5-codex"
    assert fallback_ladder("codex") == ()
    record_model_cooldown("codex", codex_model, "quota", ttl_seconds=COOLDOWN_SECONDS)
    exited = flow.run("codex", codex_model)
    _assert_refused_without_a_step_down(exited, flow, capsys)
    assert flow.probe.probed_models == []


def test_a_model_outside_the_ladder_still_refuses(flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]) -> None:
    off_ladder_model = "gemini-3.8-flash-medium"
    assert fallback_ladder("antigravity") != ()
    assert next_fallback_model("antigravity", off_ladder_model) is None
    record_model_cooldown("antigravity", off_ladder_model, "quota", ttl_seconds=COOLDOWN_SECONDS)
    exited = flow.run("antigravity", off_ladder_model)
    _assert_refused_without_a_step_down(exited, flow, capsys)
    assert flow.probe.probed_models == []


def test_every_lower_rung_in_cooldown_still_refuses(flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]) -> None:
    for rung in fallback_ladder("claude"):
        record_model_cooldown("claude", rung, "quota", ttl_seconds=COOLDOWN_SECONDS)
    exited = flow.run("claude", FABLE)
    _assert_refused_without_a_step_down(exited, flow, capsys)
    assert flow.probe.probed_models == []


def test_the_last_rung_out_of_quota_still_refuses(flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]) -> None:
    flow.answer_quota(claude_haiku_4_5=PER_MODEL_QUOTA)
    exited = flow.run("claude", HAIKU)
    _assert_refused_without_a_step_down(exited, flow, capsys)
    assert flow.probe.probed_models == [HAIKU]


def test_the_gate_without_a_launch_refuses_after_one_probe(
    flow: _StubbedFlow, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    flow.answer_quota(claude_fable_5_2=PER_MODEL_QUOTA)
    monkeypatch.setattr("sandbox_executor.cli.preflight.run_preflight_probe", flow.probe)
    result = cli.preflight_gate("claude", FABLE)
    assert result is not None
    assert (result.status, result.model) == (PreflightStatus.QUOTA_EXHAUSTED, FABLE)
    assert flow.probe.probed_models == [FABLE]
    stderr = capsys.readouterr().err
    assert REFUSAL_LINE in stderr
    assert STEP_DOWN_PREFIX not in stderr


def test_the_chooser_is_scoped_to_the_launch_that_installed_it(flow: _StubbedFlow) -> None:
    record_model_cooldown("claude", FABLE, "quota", ttl_seconds=COOLDOWN_SECONDS)
    flow.run("claude", FABLE)
    assert len(flow.pipeline_contexts) == 1
    assert cli_preflight._quota_replacement_chooser.get() is None
    result = cli.preflight_gate("claude", FABLE)
    assert result is not None
    assert (result.ok, result.model) == (False, FABLE)


def test_a_launch_naming_fable_after_its_cooldown_expired_probes_and_runs_on_fable(
    flow: _StubbedFlow, capsys: pytest.CaptureFixture[str]
) -> None:
    two_hours_ago = time.time() - 7200
    record_model_cooldown("claude", FABLE, "quota", now=two_hours_ago, ttl_seconds=60)
    flow.run("claude", FABLE)
    [context] = flow.pipeline_contexts
    assert context.model == FABLE
    assert flow.step_down_lines() == []
    assert flow.probe.probed_models == [FABLE]
    assert STEP_DOWN_PREFIX not in capsys.readouterr().err


def test_a_resume_keeps_the_stepped_down_model_until_fable_is_named_again(
    isolated_cooldown_and_discovery: Path,
) -> None:
    stepped_down = FlowContext(agent="claude", model=OPUS_5_6)
    kept = resolve_resumed_runner(argparse.Namespace(agent=None, model=None), stepped_down, "checkpoint.json")
    assert kept == ("claude", OPUS_5_6)
    named = resolve_resumed_runner(argparse.Namespace(agent=None, model="fable"), stepped_down, "checkpoint.json")
    assert named == ("claude", FABLE)
