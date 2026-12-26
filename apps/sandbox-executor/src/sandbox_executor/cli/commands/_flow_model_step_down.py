from __future__ import annotations

import argparse
import contextlib
import os
import sys
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from sandbox_executor import preflight_cooldown
from sandbox_executor.claude_json_output import extract_claude_error
from sandbox_executor.cli.preflight import quota_replacement_scope
from sandbox_executor.flow.limit_wait import WAITING, decide_limit_wait
from sandbox_executor.flow_limits import LIMIT_WAIT_MAX_SECONDS_ENV, limit_wait_max_seconds_from_env
from sandbox_executor.model_tiers import next_fallback_model
from sandbox_executor.preflight import PreflightResult
from sandbox_executor.provider_limits import LimitScope, ResetTime, limit_scope_of_probe
from sandbox_executor.quota_park import RECORD_TIME_FORMAT, ExhaustedRunner, QuotaStop, build_record
from sandbox_executor.quota_step_down import continue_on_next_rung, step_down_for_quota

LAUNCH_GATE = "launch"


class FlowLog(Protocol):
    def log(self, message: str) -> None: ...


@dataclass
class LaunchModelStepDown:
    agent: str
    model: str
    lines: list[str] = field(default_factory=list)
    sleep: Callable[[float], None] = field(default_factory=lambda: time.sleep)
    waited_for_an_account_reset: bool = False

    def log(self, message: str) -> None:
        self.lines.append(message)
        print(message, file=sys.stderr)

    def write_lines_to(self, context: FlowLog) -> None:
        for line in self.lines:
            context.log(line)

    def choose_replacement(self, judged_model: str, result: PreflightResult, quota_reset: ResetTime) -> str | None:
        ladder_has_a_lower_rung = next_fallback_model(self.agent, judged_model) is not None
        if not ladder_has_a_lower_rung:
            return None
        exhausted = ExhaustedRunner(self.agent, judged_model)
        if self._waited_out_an_account_limit(exhausted, self._limit_text(result), quota_reset.reset_at):
            return judged_model
        if result.hint.startswith(preflight_cooldown.COOLDOWN_HINT_PREFIX):
            record = self._continue_past_recorded_cooldown(exhausted, quota_reset)
        else:
            record = self._step_down_from_probe_answer(exhausted, result, quota_reset)
        return record["replacement_model"] if record is not None else None

    def _limit_text(self, result: PreflightResult) -> str:
        if not result.hint.startswith(preflight_cooldown.COOLDOWN_HINT_PREFIX):
            return result.output_excerpt
        provider_marker = preflight_cooldown.read_active_marker(preflight_cooldown.marker_path(self.agent))
        return provider_marker.output_excerpt if provider_marker is not None else ""

    def _waited_out_an_account_limit(
        self, exhausted: ExhaustedRunner, limit_text: str, named_reset: datetime | None
    ) -> bool:
        # why: one wait per launch, so a provider that keeps naming new resets cannot hold the launch in a loop.
        if self.waited_for_an_account_reset or named_reset is None:
            return False
        if not _covers_the_account(limit_text):
            return False
        now = datetime.now(UTC)
        window_seconds = limit_wait_max_seconds_from_env()
        stop = QuotaStop(named_reset, account_wide=True)
        record = build_record(LAUNCH_GATE, exhausted, stop, now.strftime(RECORD_TIME_FORMAT))
        decision = decide_limit_wait(record, now, window_seconds)
        if decision.kind != WAITING:
            return False
        self.log(
            f"Account limit: {exhausted.agent} / {exhausted.model} is stopped by a limit that covers the whole "
            f"account; waiting {decision.seconds:.0f}s until {record['resume_after']} "
            f"({LIMIT_WAIT_MAX_SECONDS_ENV}={window_seconds}), then probing the same model again."
        )
        self.sleep(decision.seconds)
        _forget_provider_cooldown_the_probe_recorded(exhausted)
        self.waited_for_an_account_reset = True
        return True

    def _continue_past_recorded_cooldown(
        self, exhausted: ExhaustedRunner, quota_reset: ResetTime
    ) -> dict[str, Any] | None:
        provider_marker = preflight_cooldown.read_active_marker(preflight_cooldown.marker_path(self.agent))
        if provider_marker is not None:
            return None
        stop = QuotaStop(quota_reset.reset_at, unknown_zone=quota_reset.unknown_zone)
        return continue_on_next_rung(self, exhausted, stop, datetime.now(UTC))

    def _step_down_from_probe_answer(
        self, exhausted: ExhaustedRunner, result: PreflightResult, quota_reset: ResetTime
    ) -> dict[str, Any] | None:
        stop = QuotaStop(
            quota_reset.reset_at,
            account_wide=_covers_the_account(result.output_excerpt),
            unknown_zone=quota_reset.unknown_zone,
        )
        record = step_down_for_quota(self, exhausted, stop)
        if record is not None:
            _forget_provider_cooldown_the_probe_recorded(exhausted)
        return record


def _covers_the_account(limit_text: str) -> bool:
    # why: the probe already kept only the text that states the limit, so this reads the scope it decided on; a stored
    # why: answer that only quotes a limit covers nothing.
    scope = limit_scope_of_probe(None, limit_text, runner_error=extract_claude_error(limit_text))
    return scope is LimitScope.ACCOUNT


def _forget_provider_cooldown_the_probe_recorded(exhausted: ExhaustedRunner) -> None:
    # why: the probe files a quota answer without per-model wording as a provider-wide cooldown, which would refuse the
    # why: replacement before it is probed; the step-down has just recorded the exhausted model's own cooldown instead.
    provider_marker_path = preflight_cooldown.marker_path(exhausted.agent)
    provider_marker = preflight_cooldown.read_active_marker(provider_marker_path)
    if provider_marker is not None and provider_marker.model == exhausted.model:
        with contextlib.suppress(OSError):
            os.unlink(provider_marker_path)


@contextlib.contextmanager
def launch_model_step_down(args: argparse.Namespace, agent: str, model: str) -> Generator[LaunchModelStepDown]:
    step_down = LaunchModelStepDown(agent, model)
    # why: the flow limits scope is entered only around the pipeline, so --no-fallback is read from the arguments here.
    if getattr(args, "no_fallback", False):
        yield step_down
        return
    with quota_replacement_scope(step_down.choose_replacement):
        yield step_down
