from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_failure_detail import DetailLookup, short_sha
from sandbox_executor.flow.github.ci_slowest_tests import _CONTROL_CHARS, MAX_TEST_NAME_CHARS
from sandbox_executor.flow.review.ci_failure_routing import (
    NOISE_TIMING,
    FailedRun,
    _ClassifiedRun,
    _ReasonedBlock,
    _reruns_spent,
    record_routing,
)
from sandbox_executor.flow.review.timing_gate_touch import (
    _SECOND_RUN,
    _TEST_RESULT,
    _GateReaders,
    _gh_reader,
    _read_twice,
    _timed_jobs,
    _TimedJob,
    _UnreadableError,
)
from sandbox_executor.knowledge import CredentialRedactor

_MAX_JOBS_NAMED = 3
_UNKNOWN_CHECKPOINT = "<the flow checkpoint>"


@dataclass(frozen=True)
class _TimingDecision:
    stop_reason: str = ""
    left_out: tuple[FailedRun, ...] = ()
    handed_over: tuple[_ClassifiedRun, ...] = ()


def _shown(name: str) -> str:
    # why: a job name is untrusted text that reaches a log, a comment and the checkpoint
    printable = _CONTROL_CHARS.sub("", name)
    return CredentialRedactor.redact_text(printable)[:MAX_TEST_NAME_CHARS]


def _lookup_twice(context: FlowContext, head: str, lookup: DetailLookup) -> DetailLookup:
    unread: set[str] = set()

    def read(check: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return _read_twice(_TEST_RESULT, lambda: lookup(check))
        except _UnreadableError as missing:
            name = _shown(str(check.get("name") or ""))
            # why: one failure is classified more than once, but it is named once
            if name not in unread:
                unread.add(name)
                context.log(
                    f"CI failure on {short_sha(head)}: {missing} of {name} could not be read, so it is handled as a "
                    "real failure."
                )
            return None

    return read


def _both_times(job: _TimedJob) -> str:
    if job.newest is None or job.earlier is None:
        return _shown(job.job)
    return (
        f"{_shown(job.job)} (last two runs {job.earlier.seconds:.0f} s and {job.newest.seconds:.0f} s, "
        f"limit {job.newest.limit:.0f} s)"
    )


def _stop_reason(context: FlowContext, jobs: Sequence[_TimedJob], stage: str) -> str:
    # why: a shard is judged for its own check and again for its roll-up, but it is one job
    slow = list(dict.fromkeys(map(_both_times, jobs)))
    named = ", ".join(slow[:_MAX_JOBS_NAMED])
    more = f" and {len(slow) - _MAX_JOBS_NAMED} more" if len(slow) > _MAX_JOBS_NAMED else ""
    reruns = " && ".join(f"gh run rerun {run_id} --failed" for run_id in dict.fromkeys(job.run_id for job in jobs))
    checkpoint = shlex.quote(context.checkpoint_path) if context.checkpoint_path else _UNKNOWN_CHECKPOINT
    return (
        f"only the timing gate is red, also after the rerun: {named}{more}; all tests passed and the branch does not "
        f"touch the job. Run the failed job again with `{reruns}`, then resume with "
        f"`holon flow --checkpoint {checkpoint} --from-stage {stage}`"
    )


def _only_kept(context: FlowContext, head: str, classes: Sequence[_ClassifiedRun], kept: set[str]) -> _TimingDecision:
    left_out = tuple(run for run, _cls in classes if run.name not in kept)
    if left_out:
        names = ", ".join(dict.fromkeys(_shown(run.name) for run in left_out))
        context.log(
            f"Timing gate on {short_sha(head)}: the branch does not touch {names}; "
            "only the other failed checks are handled as a finding."
        )
    return _TimingDecision(left_out=left_out, handed_over=tuple(entry for entry in classes if entry[0].name in kept))


def _decide(
    context: FlowContext, head: str, classes: Sequence[_ClassifiedRun], jobs: Sequence[_TimedJob], stage: str
) -> _TimingDecision:
    # why: a finding names checks only, so a name that also stands for another failure stays in it
    kept = {job.check for job in jobs if not job.untouched} | {run.name for run, cls in classes if cls != NOISE_TIMING}
    if kept:
        return _only_kept(context, head, classes, kept)
    if any(_reruns_spent(context, head, job.run_id) < 1 for job in jobs):
        return _TimingDecision()
    if any(job.earlier is None for job in jobs):
        raise _UnreadableError(_SECOND_RUN)
    return _TimingDecision(stop_reason=_stop_reason(context, jobs, stage))


def _judge_timing_gates(
    context: FlowContext, head: str, classes: Sequence[_ClassifiedRun], proxy_env: Mapping[str, str], stage: str
) -> _TimingDecision:
    timing = [run for run, cls in classes if cls == NOISE_TIMING]
    if not timing:
        return _TimingDecision()
    try:
        jobs = _timed_jobs(context, head, timing, _GateReaders(_gh_reader(context.target_worktree, proxy_env)))
        return _decide(context, head, classes, jobs, stage)
    except _UnreadableError as missing:
        context.log(
            f"Timing gate on {short_sha(head)}: {missing} could not be read, so whether the branch touches the job is "
            "not judged and the failure is handled as a finding."
        )
        return _TimingDecision()


def _record_timing_stop(context: FlowContext, head: str, runs: Sequence[FailedRun], reason: str) -> None:
    routing = record_routing(context, head, NOISE_TIMING, _ReasonedBlock(reason), runs)
    context.log(
        f"CI failure on {short_sha(head)} stops the flow: {reason}; the resolver is not dispatched "
        f"(routing row {routing.get('action_id') or 'not written'})."
    )
