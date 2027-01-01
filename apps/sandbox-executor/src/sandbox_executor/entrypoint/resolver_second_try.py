from __future__ import annotations

import dataclasses
import os
import signal
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeGuard

from sandbox_executor.budgets import _ACTIVE_STAGE_TIMER, StageTimer, active_stage_timer, load_budgets
from sandbox_executor.entrypoint.executor.oom_reason import CGROUP_DIR, memory_max_bytes
from sandbox_executor.entrypoint.resolver_second_try_support import (
    _ACTIVE_PROCESS_TRACKER as _ACTIVE_PROCESS_TRACKER,
)
from sandbox_executor.entrypoint.resolver_second_try_support import (
    PartialCopyError as PartialCopyError,
)
from sandbox_executor.entrypoint.resolver_second_try_support import (
    TurnProcessTracker as TurnProcessTracker,
)
from sandbox_executor.entrypoint.resolver_second_try_support import (
    committed_paths_since,
    save_partial_copy,
    uncommitted_resolver_paths,
)
from sandbox_executor.entrypoint.resolver_turn_failure import signal_for_exit_code
from sandbox_executor.resolver_result import bounded_output_tail

_CUT_OFF_KINDS = frozenset({"stall", "turn", "signal", "oom"})
_MIB = 1024**2
_clock = time.monotonic


@dataclass(frozen=True)
class TurnCutCause:
    kind: str
    elapsed_seconds: float
    output_tail: str
    description: str
    returncode: int | None = None
    signal_name: str | None = None
    budget_seconds: float | None = None
    silence_seconds: float | None = None
    memory_limit_mib: int | None = None


@dataclass(frozen=True)
class TurnEndSnapshot:
    elapsed_seconds: float
    output_tail: str
    returncode: int = 0
    breach: Any = None
    quota_stop: Any = None
    oom_before: int = 0
    oom_after: int = 0
    cgroup_dir: str = CGROUP_DIR


def is_cut_off_cause(cause: TurnCutCause | None) -> TypeGuard[TurnCutCause]:
    return cause is not None and cause.kind in _CUT_OFF_KINDS


def _classify_breach(snapshot: TurnEndSnapshot) -> TurnCutCause:
    breach = snapshot.breach
    budget_name = getattr(breach, "budget_name", None)
    raw_budget = getattr(breach, "budget_seconds", None)
    limit = float(raw_budget) if raw_budget is not None else None
    if budget_name == "stall":
        raw_elapsed = getattr(breach, "elapsed_seconds", None)
        silence = float(raw_elapsed) if raw_elapsed is not None else snapshot.elapsed_seconds
        desc = (
            f"silence limit of {limit:.0f}s exceeded after {silence:.1f}s of silence"
            if limit is not None
            else str(breach)
        )
        return TurnCutCause(
            "stall",
            snapshot.elapsed_seconds,
            snapshot.output_tail,
            desc,
            returncode=snapshot.returncode,
            budget_seconds=limit,
            silence_seconds=silence,
        )
    if budget_name == "stage":
        return TurnCutCause(
            "stage",
            snapshot.elapsed_seconds,
            snapshot.output_tail,
            str(breach),
            returncode=snapshot.returncode,
            budget_seconds=limit,
        )
    desc = (
        f"turn limit of {limit:.0f}s exceeded after {snapshot.elapsed_seconds:.0f}s"
        if limit is not None
        else str(breach)
    )
    return TurnCutCause(
        "turn",
        snapshot.elapsed_seconds,
        snapshot.output_tail,
        desc,
        returncode=snapshot.returncode,
        budget_seconds=limit,
    )


def _classify_signal(snapshot: TurnEndSnapshot, sig: signal.Signals) -> TurnCutCause:
    if sig is signal.SIGKILL and snapshot.oom_after > snapshot.oom_before:
        limit_bytes = memory_max_bytes(snapshot.cgroup_dir)
        mib = round(limit_bytes / _MIB) if limit_bytes is not None else None
        desc = (
            f"SIGKILL after a container memory kill at the {mib} MiB memory limit"
            if mib is not None
            else "SIGKILL after a kernel memory kill"
        )
        return TurnCutCause(
            "oom",
            snapshot.elapsed_seconds,
            snapshot.output_tail,
            desc,
            returncode=snapshot.returncode,
            signal_name=sig.name,
            memory_limit_mib=mib,
        )
    desc = f"ended by signal {sig.name} (code {snapshot.returncode})"
    return TurnCutCause(
        "signal",
        snapshot.elapsed_seconds,
        snapshot.output_tail,
        desc,
        returncode=snapshot.returncode,
        signal_name=sig.name,
    )


def classify_turn_cut_cause(snapshot: TurnEndSnapshot) -> TurnCutCause:
    if snapshot.breach is not None:
        return _classify_breach(snapshot)
    if snapshot.quota_stop is not None:
        return TurnCutCause(
            "quota",
            snapshot.elapsed_seconds,
            snapshot.output_tail,
            "usage limit reached",
            returncode=snapshot.returncode,
        )
    sig = signal_for_exit_code(snapshot.returncode)
    if sig is not None:
        return _classify_signal(snapshot, sig)
    if snapshot.returncode != 0:
        return TurnCutCause(
            "exit",
            snapshot.elapsed_seconds,
            snapshot.output_tail,
            f"exited with code {snapshot.returncode}",
            returncode=snapshot.returncode,
        )
    return TurnCutCause("no_output", snapshot.elapsed_seconds, snapshot.output_tail, "produced no usable output")


def cut_turn_record(try_number: int, cause: TurnCutCause, patch_path: str | None) -> dict[str, Any]:
    return {
        "try_number": try_number,
        "kind": cause.kind,
        "reason": cause.description,
        "elapsed_seconds": round(cause.elapsed_seconds, 1),
        "output_tail": bounded_output_tail(cause.output_tail),
        "patch_path": patch_path,
        "signal_name": cause.signal_name,
        "silence_limit_seconds": cause.budget_seconds if cause.kind == "stall" else None,
        "silence_seconds": round(cause.silence_seconds, 1) if cause.silence_seconds is not None else None,
        "memory_limit_mib": cause.memory_limit_mib,
    }


def build_second_try_prompt(
    original_prompt: str,
    cause: TurnCutCause,
    changed_files: Sequence[str],
    patch_path: str | None,
) -> str:
    files_block = (
        "Files changed in the previous try:\n" + "\n".join(f"- `{path}`" for path in changed_files)
        if changed_files
        else "Files changed in the previous try: none."
    )
    copy_line = (
        f"A copy of the uncommitted edits from the first try is saved at `{patch_path}` (leave that copy untouched)."
        if patch_path
        else "No uncommitted edits were present to copy before this try."
    )
    oom_line = (
        "\nBecause the previous try hit the container memory limit, do not run many commands at a time."
        if cause.kind == "oom"
        else ""
    )
    return (
        f"{original_prompt}\n\n"
        "## Previous try was cut off (second and final try)\n\n"
        f"Your previous try ended early: {cause.description} (after {cause.elapsed_seconds:.0f}s).\n"
        f"{files_block}\n"
        f"{copy_line}\n"
        "These edits are not tested; inspect what is in the working tree, keep what is right, finish the remaining "
        f"work, and write the complete JSON list of dispositions again.{oom_line}\n"
    )


def log_cut_turn(record: Mapping[str, Any]) -> None:
    parts = [f"Resolver cut try {record['try_number']}: {record['reason']} after {record['elapsed_seconds']}s"]
    if record.get("patch_path"):
        parts.append(f"saved copy: {record['patch_path']}")
    if record.get("output_tail"):
        parts.append(f"last output: {record['output_tail']}")
    print("; ".join(parts), file=sys.stderr)


@dataclass
class ResolverSecondTry:
    repo_dir: str
    head_branch: str
    iteration: int
    pre_resolver_head: str
    wrapped_take_turn: Callable[[str], tuple[Any, dict[str, Any] | None, list[dict[str, Any]]]]
    timer: StageTimer = field(
        default_factory=lambda: StageTimer("review", load_budgets(os.environ).stage_seconds("review_iteration"), _clock)
    )
    used: bool = False
    cut_turns: list[dict[str, Any]] = field(default_factory=list)

    def _run_tracked(self, prompt: str) -> tuple[Any, dict[str, Any] | None, list[dict[str, Any]], TurnProcessTracker]:
        tracker = TurnProcessTracker()
        timer = _ACTIVE_STAGE_TIMER.get() or self.timer
        token = _ACTIVE_PROCESS_TRACKER.set(tracker)
        try:
            with active_stage_timer(timer):
                attempt, quota_park, step_downs = self.wrapped_take_turn(prompt)
        finally:
            _ACTIVE_PROCESS_TRACKER.reset(token)
        return attempt, quota_park, step_downs, tracker

    def _record_cut(self, cause: TurnCutCause, patch_path: str | None) -> None:
        record = cut_turn_record(len(self.cut_turns) + 1, cause, patch_path)
        self.cut_turns.append(record)
        log_cut_turn(record)

    def _is_eligible(self, attempt: Any, quota_park: dict[str, Any] | None) -> bool:
        timer = _ACTIVE_STAGE_TIMER.get() or self.timer
        return (
            not self.used
            and attempt.quota_stop is None
            and quota_park is None
            and not getattr(attempt, "head_refused", False)
            and timer.has_time_left()
        )

    def take_turn(self, prompt: str) -> tuple[Any, dict[str, Any] | None, list[dict[str, Any]]]:
        attempt, quota_park, step_downs, tracker = self._run_tracked(prompt)
        cause = getattr(attempt, "turn_cause", None)
        if attempt.error is None or not is_cut_off_cause(cause):
            return attempt, quota_park, step_downs
        tracker.terminate_tracked_processes()
        if not self._is_eligible(attempt, quota_park):
            self._record_cut(cause, None)
            return attempt, quota_park, step_downs
        try:
            uncommitted = uncommitted_resolver_paths(self.repo_dir)
            patch_path = save_partial_copy(self.repo_dir, self.iteration, uncommitted) if uncommitted else None
        except (PartialCopyError, OSError, UnicodeError) as exc:
            print(f"Resolver second try skipped: could not save partial edits: {exc}", file=sys.stderr)
            self._record_cut(cause, None)
            return attempt, quota_park, step_downs
        self._record_cut(cause, patch_path)
        self.used = True
        committed = committed_paths_since(self.repo_dir, self.pre_resolver_head)
        changed = list(dict.fromkeys([*committed, *uncommitted]))
        second_prompt = build_second_try_prompt(prompt, cause, changed, patch_path)
        second, second_park, second_downs, second_tracker = self._run_tracked(second_prompt)
        combined_downs = [*step_downs, *second_downs]
        second_cause = getattr(second, "turn_cause", None)
        if second.error is not None and is_cut_off_cause(second_cause):
            second_tracker.terminate_tracked_processes()
            self._record_cut(second_cause, None)
        if second.error is None:
            return second, second_park, combined_downs
        parts = [attempt.error, f"Second try failed: {second.error}"]
        if patch_path:
            parts.append(f"Saved first-try edits copy: {patch_path}")
        merged = dataclasses.replace(
            second, error="; ".join(parts), output_tail=second.output_tail or attempt.output_tail
        )
        return merged, second_park or quota_park, combined_downs
