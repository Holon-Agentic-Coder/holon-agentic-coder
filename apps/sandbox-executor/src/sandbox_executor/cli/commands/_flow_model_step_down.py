from __future__ import annotations

import argparse
import contextlib
import os
import sys
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from sandbox_executor import preflight_cooldown
from sandbox_executor.cli.preflight import quota_replacement_scope
from sandbox_executor.model_tiers import next_fallback_model
from sandbox_executor.preflight import PreflightResult
from sandbox_executor.provider_limits import LimitScope, limit_scope
from sandbox_executor.quota_park import ExhaustedRunner, QuotaStop
from sandbox_executor.quota_step_down import continue_on_next_rung, step_down_for_quota


class FlowLog(Protocol):
    def log(self, message: str) -> None: ...


@dataclass
class LaunchModelStepDown:
    agent: str
    model: str
    lines: list[str] = field(default_factory=list)

    def log(self, message: str) -> None:
        self.lines.append(message)
        print(message, file=sys.stderr)

    def write_lines_to(self, context: FlowLog) -> None:
        for line in self.lines:
            context.log(line)

    def choose_replacement(
        self, judged_model: str, result: PreflightResult, named_reset: datetime | None
    ) -> str | None:
        ladder_has_a_lower_rung = next_fallback_model(self.agent, judged_model) is not None
        if not ladder_has_a_lower_rung:
            return None
        exhausted = ExhaustedRunner(self.agent, judged_model)
        if result.hint.startswith(preflight_cooldown.COOLDOWN_HINT_PREFIX):
            record = self._continue_past_recorded_cooldown(exhausted, named_reset)
        else:
            record = self._step_down_from_probe_answer(exhausted, result, named_reset)
        return record["replacement_model"] if record is not None else None

    def _continue_past_recorded_cooldown(
        self, exhausted: ExhaustedRunner, named_reset: datetime | None
    ) -> dict[str, Any] | None:
        provider_marker = preflight_cooldown.read_active_marker(preflight_cooldown.marker_path(self.agent))
        if provider_marker is not None:
            return None
        return continue_on_next_rung(self, exhausted, QuotaStop(named_reset), datetime.now(UTC))

    def _step_down_from_probe_answer(
        self, exhausted: ExhaustedRunner, result: PreflightResult, named_reset: datetime | None
    ) -> dict[str, Any] | None:
        covers_the_account = limit_scope(result.output_excerpt) is LimitScope.ACCOUNT
        stop = QuotaStop(named_reset, account_wide=covers_the_account)
        record = step_down_for_quota(self, exhausted, stop)
        if record is not None:
            _forget_provider_cooldown_the_probe_recorded(exhausted)
        return record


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
