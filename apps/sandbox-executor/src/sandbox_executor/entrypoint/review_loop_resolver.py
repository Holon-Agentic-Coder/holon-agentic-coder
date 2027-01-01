from __future__ import annotations

import argparse
import contextlib
import contextvars
import dataclasses
import functools
import json
import os
import sys
import time
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.agent_runner import get_runner
from sandbox_executor.budgets import _ACTIVE_STAGE_TIMER, load_budgets
from sandbox_executor.entrypoint.contradicting_test_proof import record_contradicting_tests
from sandbox_executor.entrypoint.executor.oom_reason import CGROUP_DIR, memory_max_bytes, oom_kill_count
from sandbox_executor.entrypoint.rejected_attempt import load_rejected_attempt, read_saved_patch
from sandbox_executor.entrypoint.resolver_prompt_delivery import delivered_prompt
from sandbox_executor.entrypoint.resolver_turn_failure import (
    TurnCutCause,
    exit_description,
    run_turn_retrying_network_failures,
    signal_of_exit_code,
    without_benign_warnings,
)
from sandbox_executor.entrypoint.review_loop_prompt import (
    FindingDisposition,
    FindingRow,
    _load_resolver_touch_set,
    _read_json_payload,
    serialize_finding_disposition,
)
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS, drained
from sandbox_executor.flow_limits import NO_FALLBACK_PAYLOAD_KEY, active_flow_limits, flow_limits_scope
from sandbox_executor.out_of_touch_set_evidence import remove_contradicting_test_proof
from sandbox_executor.quota_park import PAYLOAD_KEY as QUOTA_PARK_KEY
from sandbox_executor.quota_park import (
    RECORD_TIME_FORMAT,
    REVIEW_STAGE,
    ExhaustedRunner,
    QuotaStop,
    build_record,
    parked_line,
    read_quota_stop,
    rendered_quota_cause,
)
from sandbox_executor.quota_step_down import PAYLOAD_KEY as STEP_DOWNS_KEY
from sandbox_executor.quota_step_down import step_down_for_quota
from sandbox_executor.resolver_result import RESOLVER_RESULT_MARKER, TEST_RUNS_KEY, bounded_output_tail
from sandbox_executor.turns import TurnResult, run_turn

_clock = time.monotonic
_cgroup_dir = CGROUP_DIR
_MIB = 1024**2
_ACTIVE_TURN_HOOKS: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "holon_active_turn_hooks", default=None
)


@contextlib.contextmanager
def active_turn_hooks(hooks: dict[str, Any]) -> Generator[None]:
    token = _ACTIVE_TURN_HOOKS.set(hooks)
    try:
        yield
    finally:
        _ACTIVE_TURN_HOOKS.reset(token)


def _resolver_no_fallback(findings_source: str | None) -> bool:
    payload = _read_json_payload(findings_source)
    return isinstance(payload, dict) and bool(payload.get(NO_FALLBACK_PAYLOAD_KEY))


class ResolverTurnError(RuntimeError):
    def __init__(
        self,
        message: str,
        output_tail: str = "",
        *,
        quota_stop: QuotaStop | None = None,
        quota_cause: str | None = None,
        cause: TurnCutCause | None = None,
    ) -> None:
        super().__init__(message)
        self.output_tail = output_tail
        self.quota_stop = quota_stop
        self.quota_cause = quota_cause
        self.cause = cause


def _turn_result_of(outcome: Any, code: int) -> TurnResult:
    if isinstance(outcome, TurnResult):
        return outcome
    return TurnResult(
        returncode=code,
        stdout=getattr(outcome, "stdout", "") or "",
        stderr=getattr(outcome, "stderr", "") or "",
        breach=None,
    )


def _classify_resolver_turn_failure(code: int, outcome: Any) -> tuple[str, QuotaStop | None, str | None]:
    cause = rendered_quota_cause(_turn_result_of(outcome, code), datetime.now(UTC))
    if cause:
        label = f"exited with code {code} ({cause}): usage limit reached"
        return label, read_quota_stop(label) or QuotaStop(), cause
    start_error = getattr(outcome, "start_error", None)
    label = f"exited with code {code} ({start_error})" if start_error else exit_description(code)
    return label, None, None


def _build_exit_error(
    role: str,
    code: int,
    outcome: Any,
    elapsed_seconds: float,
    oom_killed: bool,
) -> ResolverTurnError:
    output = f"{getattr(outcome, 'stdout', '') or ''}\n{getattr(outcome, 'stderr', '') or ''}"
    tail = bounded_output_tail(without_benign_warnings(output))
    label, quota_stop, quota_cause = _classify_resolver_turn_failure(code, outcome)
    if quota_stop is not None:
        cause = TurnCutCause("quota", label, elapsed_seconds, tail, exit_code=code)
        return ResolverTurnError(
            f"{role} agent {label} after {elapsed_seconds:.0f}s",
            tail,
            quota_stop=quota_stop,
            quota_cause=quota_cause,
            cause=cause,
        )
    sig = None if getattr(outcome, "start_error", None) else signal_of_exit_code(code)
    if sig is not None and sig.name == "SIGKILL" and oom_killed:
        limit_bytes = memory_max_bytes(_cgroup_dir)
        limit_mib = round(limit_bytes / _MIB) if limit_bytes is not None else None
        mem_detail = f"container memory limit {limit_mib} MiB" if limit_mib is not None else "memory kill by the kernel"
        cause = TurnCutCause(
            "memory",
            f"{label}; {mem_detail}",
            elapsed_seconds,
            tail,
            exit_code=code,
            signal_name=sig.name,
            oom_killed=True,
            memory_limit_mib=limit_mib,
        )
        return ResolverTurnError(f"{role} agent {label} after {elapsed_seconds:.0f}s; {mem_detail}", tail, cause=cause)
    if sig is not None:
        cause = TurnCutCause("signal", label, elapsed_seconds, tail, exit_code=code, signal_name=sig.name)
        return ResolverTurnError(f"{role} agent {label} after {elapsed_seconds:.0f}s", tail, cause=cause)
    cause = TurnCutCause("exit", label, elapsed_seconds, tail, exit_code=code)
    return ResolverTurnError(f"{role} agent {label} after {elapsed_seconds:.0f}s", tail, cause=cause)


def run_budgeted_turn(repo_dir: str, agent_name: str, model_name: str, prompt: str, role: str = "Resolver") -> None:
    runner = get_runner(agent_name)
    # why: the HOLON_TURN_*_SECONDS budgets of the executor and planner apply to the resolver too
    turn_budgets = load_budgets(os.environ).turn
    with delivered_prompt(runner, model_name, prompt) as delivery:
        if delivery is None:
            raise AttributeError(
                f"Runner for agent '{agent_name}' satisfies neither 'build_command' nor 'compose_cmd' contract"
            )
        extra_kwargs = dict(delivery.run_turn_kwargs)
        bound_keys = set(getattr(run_turn, "keywords", {}) or ()) | set(extra_kwargs)
        for key, value in (_ACTIVE_TURN_HOOKS.get() or {}).items():
            if key not in bound_keys:
                extra_kwargs[key] = value
        run_delivered_turn = functools.partial(
            run_turn,
            delivery.cmd,
            cwd=repo_dir,
            turn_budgets=turn_budgets,
            watch_tree=repo_dir,
            stage_timer=_ACTIVE_STAGE_TIMER.get(),
            **extra_kwargs,
        )
        oom_before = oom_kill_count(_cgroup_dir)
        started = _clock()
        outcome = run_turn_retrying_network_failures(run_delivered_turn)
        elapsed_seconds = max(0.0, _clock() - started)
        oom_after = oom_kill_count(_cgroup_dir)
    # why: a failed turn decides nothing, so its exit code is checked before any dispositions file it left behind
    code = getattr(outcome, "returncode", getattr(outcome, "exit_code", 0))
    output = f"{getattr(outcome, 'stdout', '') or ''}\n{getattr(outcome, 'stderr', '') or ''}"
    breach = getattr(outcome, "breach", None)
    if breach is not None:  # why: a timed-out turn decides nothing, even when the runner exits 0 on SIGTERM
        tail = bounded_output_tail(without_benign_warnings(output))
        cause = TurnCutCause(
            getattr(breach, "budget_name", None) or "turn",
            str(breach),
            elapsed_seconds,
            tail,
            exit_code=code,
            budget_seconds=getattr(breach, "budget_seconds", None),
            breach_elapsed_seconds=getattr(breach, "elapsed_seconds", None),
        )
        raise ResolverTurnError(f"{role} agent timed out: {breach} after {elapsed_seconds:.0f}s", tail, cause=cause)
    if code != 0:
        raise _build_exit_error(role, code, outcome, elapsed_seconds, oom_after > oom_before)


def _run_resolver_agent(
    repo_dir: str,
    agent_name: str,
    model_name: str,
    prompt: str,
    dispositions_path: str,
) -> list[dict[str, Any]]:
    os.makedirs(os.path.dirname(dispositions_path), exist_ok=True)
    remove_contradicting_test_proof(repo_dir)
    run_budgeted_turn(repo_dir, agent_name, model_name, prompt)
    with contextlib.suppress(OSError, ValueError), open(dispositions_path, encoding="utf-8") as f:
        parsed = json.load(f)
        if isinstance(parsed, dict) and isinstance(parsed.get("dispositions"), list):
            return parsed["dispositions"]
        if isinstance(parsed, list):
            return parsed
    raise ResolverTurnError(
        "Resolver agent produced no usable output",
        cause=TurnCutCause("no_output", "produced no usable output", 0.0, ""),
    )


@dataclasses.dataclass(frozen=True)
class _ResolverTurnAttempt:
    raw_dispositions: list[dict[str, Any]]
    error: str | None
    output_tail: str
    quota_stop: QuotaStop | None = None
    cause: TurnCutCause | None = None
    head_refused: bool = False


@dataclasses.dataclass
class _ResolverStepDownTarget:
    agent: str
    model: str
    execute_turn: Callable[..., _ResolverTurnAttempt]
    no_fallback: bool = False
    log: Callable[..., None] = dataclasses.field(
        default_factory=lambda: lambda message: print(message, file=sys.stderr),
        init=False,
        repr=False,
        compare=False,
    )


@dataclasses.dataclass(frozen=True)
class _ResolverRunOutcome:
    dispositions: tuple[FindingDisposition, ...]
    head_sha: str
    lint_ok: bool
    tests_ok: bool
    error: str | None
    output_tail: str
    quota_park: dict[str, Any] | None = None
    model_step_downs: tuple[dict[str, Any], ...] = ()
    test_fields: dict[str, Any] = dataclasses.field(default_factory=dict)
    cut_tries: tuple[dict[str, Any], ...] = ()


def _run_resolver_with_step_down(
    repo_dir: str,
    head_branch: str,
    iteration: int,
    prompt: str,
    target: _ResolverStepDownTarget,
) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
    step_downs: list[dict[str, Any]] = []
    while True:
        attempt = target.execute_turn(repo_dir, head_branch, iteration, prompt, (target.agent, target.model))
        if attempt.error is None or attempt.quota_stop is None:
            return attempt, None, step_downs
        exhausted = ExhaustedRunner(target.agent, target.model)
        limits = active_flow_limits()
        with flow_limits_scope(dataclasses.replace(limits, no_fallback=target.no_fallback or limits.no_fallback)):
            record = step_down_for_quota(target, exhausted, attempt.quota_stop)
        if record is not None:
            step_downs.append(record)
            continue
        park = build_record(
            REVIEW_STAGE,
            exhausted,
            attempt.quota_stop,
            datetime.now(UTC).strftime(RECORD_TIME_FORMAT),
        )
        print(parked_line(park), file=sys.stderr)
        return attempt, park, step_downs


def _measure_contradicting_tests(
    args: argparse.Namespace, repo_dir: str, result: _ResolverRunOutcome, failed_tests: tuple[str, ...]
) -> None:
    findings_file = getattr(args, "findings_file", None) or getattr(args, "result_file", None)
    if findings_file and not getattr(args, "dry_run", False):
        touch_set = _load_resolver_touch_set(findings_file)
        record_contradicting_tests(repo_dir, args.iteration, touch_set, result.dispositions, failed_tests)


def _build_resolver_outcome(
    args: argparse.Namespace,
    head_branch: str,
    repo_dir: str,
    findings: list[FindingRow],
    result: _ResolverRunOutcome,
) -> dict[str, Any]:
    exit_code = 0 if result.error is None else 1
    rejected = (
        load_rejected_attempt(repo_dir, args.iteration) if findings and not result.tests_ok and result.lint_ok else None
    )
    failed_tests = rejected.failed_tests if rejected else ()
    _measure_contradicting_tests(args, repo_dir, result, failed_tests)
    payload: dict[str, Any] = {
        RESOLVER_RESULT_MARKER: True,
        "target": args.target,
        "head_branch": head_branch,
        "iteration": args.iteration,
        "dispositions": [serialize_finding_disposition(item) for item in result.dispositions],
        "head_sha": result.head_sha,
        "lint_passed": result.lint_ok,
        "tests_passed": result.tests_ok,
        "error": result.error,
        "exit_code": exit_code,
        "output_tail": bounded_output_tail(result.output_tail or result.error),
        "rejected_patch": rejected.patch_path if rejected else None,
        "rejected_patch_text": read_saved_patch(repo_dir, rejected) if rejected else "",
        "failed_tests": list(failed_tests),
        "test_summary": rejected.summary if rejected else None,
        **result.test_fields,
    }
    if test_runs := drained(RESOLVER_PRE_PUSH_RUNS):
        payload[TEST_RUNS_KEY] = test_runs
    if result.quota_park is not None:
        payload[QUOTA_PARK_KEY] = result.quota_park
    if result.model_step_downs:
        payload[STEP_DOWNS_KEY] = list(result.model_step_downs)
    if result.cut_tries:
        payload["cut_tries"] = list(result.cut_tries)
    return payload
