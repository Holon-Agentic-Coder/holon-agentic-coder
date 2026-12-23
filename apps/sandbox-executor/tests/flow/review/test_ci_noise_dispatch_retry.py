from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.adapter_runner import GH_MISSING
from sandbox_executor.flow.review import ci_noise_dispatch_retry
from sandbox_executor.flow.review.ci_failure_routing import RERUN, RESOLVE, _last_routing, _reruns_spent
from sandbox_executor.flow.review.ci_inspection import CiInspection, inspect_ci
from sandbox_executor.flow.review.ci_noise_dispatch_retry import (
    _DISPATCH_RETRY_ATTEMPTS,
    _DISPATCH_RETRY_BACKOFF_SECONDS,
    _dispatch_with_retries,
)
from sandbox_executor.flow.review.ci_noise_rerun import _dispatch, rerun_noise_once

from tests.flow.github.fake_github import ci_check_row
from tests.flow.github.test_adapter import RecordingRun
from tests.flow.review.test_ci_noise_cancel_routing import (
    HEAD,
    NEVER_READ,
    _ctx,
    _SequencePipeline,
)

RUN = "11"
RETRY_LOGGER = "sandbox_executor.flow.review.ci_noise_dispatch_retry"
RERUN_LOGGER = "sandbox_executor.flow.review.ci_noise_rerun"
ADAPTER_LOGGER = "sandbox_executor.flow.github.adapter"
NOT_DISPATCHED = "could not be dispatched; resolving."
GH_STDERR = "run 11 cannot be rerun; This workflow is already running"
GH_STDOUT = "STDOUT-THAT-MUST-STAY-OUT-OF-THE-LOG"
EXCEPTION_TEXT = "EXCEPTION-TEXT-THAT-MUST-STAY-OUT-OF-THE-LOG"
REFUSED = False


class _RefusingThenAcceptingPipeline(_SequencePipeline):
    def __init__(self, refusals: Sequence[bool | Exception]) -> None:
        super().__init__(
            [ci_check_row("test", RUN, "cancel")],
            [[ci_check_row("test", RUN, "pending")], [ci_check_row("test", RUN, "pass")]],
        )
        self.refusals = list(refusals)
        self.attempt_moments: list[float] = []

    def _record(self, kind: str, run_id: str) -> bool:
        self.attempt_moments.append(self.clock.now)
        if not self.refusals:
            return super()._record(kind, run_id)
        refusal = self.refusals.pop(0)
        if isinstance(refusal, Exception):
            raise refusal
        return False


def _rerun_noise(tmp_path: Path, pipeline: _RefusingThenAcceptingPipeline) -> tuple[Any, CiInspection]:
    ctx = _ctx(tmp_path)
    inputs = pipeline.inputs()
    return ctx, rerun_noise_once(ctx, inputs, inspect_ci(inputs, ctx), HEAD, baseline=NEVER_READ)


def _messages(caplog: pytest.LogCaptureFixture, logger_name: str) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == logger_name]


def _rerun_argvs(run: RecordingRun) -> list[list[str]]:
    return [argv for argv, _kwargs in run.calls]


def test_a_dispatch_refused_once_is_accepted_on_the_retry_without_a_resolver_pass(tmp_path: Path) -> None:
    pipeline = _RefusingThenAcceptingPipeline([REFUSED])
    ctx, after = _rerun_noise(tmp_path, pipeline)
    assert pipeline.attempt_moments == [0.0, 5.0]
    assert pipeline.dispatches == [("run", RUN)]
    assert after.ci_green is True and not after.ci_finding
    assert (_last_routing(ctx) or {}).get("decision") == RERUN
    assert _reruns_spent(ctx, HEAD, RUN) == 1
    assert not any("could not be dispatched" in line or "sent to the resolver" in line for line in ctx.logs)


def test_a_dispatch_refused_twice_spends_the_same_one_rerun_as_a_first_try_dispatch(tmp_path: Path) -> None:
    first_try = _RefusingThenAcceptingPipeline([])
    first_try_ctx, _after = _rerun_noise(tmp_path / "first_try", first_try)
    retried = _RefusingThenAcceptingPipeline([REFUSED, REFUSED])
    retried_ctx, after = _rerun_noise(tmp_path / "retried", retried)
    assert first_try.attempt_moments == [0.0]
    assert retried.attempt_moments == [0.0, 5.0, 20.0]
    assert retried.dispatches == [("run", RUN)]
    assert after.ci_green is True and not after.ci_finding
    assert _reruns_spent(retried_ctx, HEAD, RUN) == _reruns_spent(first_try_ctx, HEAD, RUN) == 1


def test_a_dispatch_refused_on_every_attempt_goes_to_the_resolver_after_exactly_three_attempts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=RETRY_LOGGER)
    pipeline = _RefusingThenAcceptingPipeline([REFUSED] * 10)
    ctx, after = _rerun_noise(tmp_path, pipeline)
    assert pipeline.attempt_moments == [0.0, 5.0, 20.0]
    assert pipeline.clock.now == 20.0
    assert pipeline.dispatches == []
    assert after.ci_green is False and after.ci_finding
    assert (_last_routing(ctx) or {}).get("decision") == RESOLVE
    assert _reruns_spent(ctx, HEAD, RUN) == 0
    assert len([line for line in ctx.logs if NOT_DISPATCHED in line]) == 1
    first, second, last = _messages(caplog, RETRY_LOGGER)
    assert all(f"run {RUN}" in message for message in (first, second, last))
    assert "attempt 1 of 3" in first and "retrying in 5s" in first
    assert "attempt 2 of 3" in second and "retrying in 15s" in second
    assert "attempt 3 of 3" in last and last.endswith("giving up")


def test_a_raised_refusal_is_retried_and_logged_by_class_without_its_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    pipeline = _RefusingThenAcceptingPipeline([RuntimeError(f"rerun exploded with {EXCEPTION_TEXT}")])
    ctx, after = _rerun_noise(tmp_path, pipeline)
    assert pipeline.attempt_moments == [0.0, 5.0]
    assert pipeline.dispatches == [("run", RUN)]
    assert after.ci_green is True and _reruns_spent(ctx, HEAD, RUN) == 1
    assert any("RuntimeError" in message for message in _messages(caplog, RERUN_LOGGER))
    assert any("attempt 1 of 3" in message for message in _messages(caplog, RETRY_LOGGER))
    assert EXCEPTION_TEXT not in caplog.text


def test_the_gh_stderr_of_a_refused_dispatch_reaches_the_log_before_the_accepted_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    run = RecordingRun((1, GH_STDOUT, GH_STDERR), (0, "", ""))
    pipeline = _RefusingThenAcceptingPipeline([])
    inputs = pipeline.inputs(github=GitHubAdapter("/repo", {}, run=run, which=lambda _: "/usr/bin/gh"))
    assert _dispatch_with_retries(_dispatch, inputs, RUN, True) is True
    assert _rerun_argvs(run) == [["gh", "run", "rerun", RUN]] * 2
    assert pipeline.clock.now == 5.0
    [reason] = _messages(caplog, ADAPTER_LOGGER)
    [attempt] = _messages(caplog, RETRY_LOGGER)
    assert GH_STDERR in reason and "attempt 1 of 3" in attempt
    assert caplog.text.index(reason) < caplog.text.index(attempt)
    assert GH_STDOUT not in caplog.text


@pytest.mark.parametrize(
    ("failed_only", "flags"),
    [(True, ["--failed"]), (False, [])],
    ids=["failed_jobs", "whole_run"],
)
def test_the_adapter_keeps_its_bool_result_and_logs_the_gh_stderr_only_when_the_rerun_fails(
    failed_only: bool, flags: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=ADAPTER_LOGGER)
    run = RecordingRun((0, GH_STDOUT, ""), (1, GH_STDOUT, f"  {GH_STDERR}\n"))
    github = GitHubAdapter("/repo", {}, run=run, which=lambda _: "/usr/bin/gh")
    assert github.rerun_run(RUN, failed_only=failed_only) is True
    assert _messages(caplog, ADAPTER_LOGGER) == []
    assert github.rerun_run(RUN, failed_only=failed_only) is False
    assert _rerun_argvs(run) == [["gh", "run", "rerun", RUN, *flags]] * 2
    [reason] = _messages(caplog, ADAPTER_LOGGER)
    assert f"run rerun {RUN}" in reason and "exit 1" in reason and reason.endswith(GH_STDERR)
    assert GH_STDOUT not in caplog.text


def test_the_adapter_names_a_reason_when_gh_is_missing_or_silent(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=ADAPTER_LOGGER)
    never_spawned = RecordingRun()
    assert GitHubAdapter("/repo", {}, run=never_spawned, which=lambda _: None).rerun_run(RUN) is False
    assert never_spawned.calls == []
    assert (
        GitHubAdapter("/repo", {}, run=RecordingRun((1, GH_STDOUT, "")), which=lambda _: "/usr/bin/gh").rerun_run(
            RUN, failed_only=True
        )
        is False
    )
    gh_missing, gh_silent = _messages(caplog, ADAPTER_LOGGER)
    assert gh_missing.endswith(GH_MISSING)
    assert not gh_silent.rstrip().endswith(":")
    assert GH_STDOUT not in caplog.text


def test_the_retry_constants_are_two_further_attempts_with_a_five_then_fifteen_second_backoff() -> None:
    assert _DISPATCH_RETRY_ATTEMPTS == 2
    assert _DISPATCH_RETRY_BACKOFF_SECONDS == (5.0, 15.0)


def test_more_attempts_than_backoff_entries_reuse_the_last_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ci_noise_dispatch_retry, "_DISPATCH_RETRY_ATTEMPTS", 4)
    pipeline = _RefusingThenAcceptingPipeline([REFUSED] * 10)
    assert _dispatch_with_retries(_dispatch, pipeline.inputs(), RUN, True) is False
    assert pipeline.attempt_moments == [0.0, 5.0, 20.0, 35.0, 50.0]
