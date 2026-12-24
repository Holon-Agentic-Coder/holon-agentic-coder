from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable
from typing import Any

from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.admission import format_blocker_provenance, format_refusal
from sandbox_executor.flow.admission_decision import AdmissionDecision, decide_admission
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow_observability_overhead import record_overhead_to_dir
from sandbox_executor.intent_payload_rules import scope_shape_violations
from sandbox_executor.intent_scope_check import DraftIntent, load_intent
from sandbox_executor.touch_set import TouchSet


def draft_touch_set(draft: DraftIntent, intent_file: str, root: str) -> TouchSet:
    paths = [entry.path for entry in draft.scope]
    if not paths:
        raise ValueError(f"intent file {intent_file} has an empty scope")
    violations = scope_shape_violations(paths, root)
    if violations:
        raise ValueError("; ".join(violations))
    touch_set = TouchSet.from_row(paths)
    if touch_set is None:
        raise ValueError(f"the scope of intent file {intent_file} is not a list of file paths")
    rejected = [path for path, entry in zip(paths, touch_set.entries, strict=True) if not entry.path]
    if rejected:
        raise ValueError(f"scope entry '{rejected[0]}' is not a file path")
    return touch_set


def _launch_draft_and_touch_set(intent_file: str, root: str) -> tuple[DraftIntent, TouchSet]:
    try:
        draft = load_intent(intent_file)
        return draft, draft_touch_set(draft, intent_file, root)
    except (ValueError, OSError) as exc:
        raise CliRefusal(f"Error: {exc}") from None


def _launch_admission_context(args: argparse.Namespace, root: str, draft: DraftIntent) -> FlowContext:
    # why: dry_run=True keeps the decision read-only, so the check takes no admission lock and writes no override row
    return FlowContext(
        target_worktree=root,
        intent_data=draft.payload,
        dry_run=True,
        token_reduce=False,
        allow_overlap=bool(getattr(args, "allow_overlap", False)),
        superseded_pull_requests=sorted(set(getattr(args, "supersedes", None) or [])),
    )


def _refusal_lines(decision: AdmissionDecision) -> list[str]:
    return [format_refusal(decision), *format_blocker_provenance(decision)]


def _sleep_one_overlap_poll(
    sleep: Callable[[float], None], poll: float, root: str, decision: AdmissionDecision
) -> None:
    started = time.monotonic()
    try:
        _sleep_one_overlap_poll(sleep, poll, root, decision)
    finally:
        elapsed = time.monotonic() - started
        record_overhead_to_dir(root, "admission", "slot_wait", elapsed, detail=format_refusal(decision))


def refuse_overlapping_launch(
    args: argparse.Namespace, context: Any | None, sleep: Callable[[float], None] = time.sleep
) -> None:
    # why: a resume replays stages Stage 3 already admitted, so re-running the decision would refuse an admitted flow
    if context is not None:
        return
    intent_file = getattr(args, "intent_file", None)
    # why: an intent derived from --issue is checked in a later slice
    if getattr(args, "dry_run", False) or not intent_file:
        return
    root = getattr(args, "target_worktree", None) or os.getcwd()
    draft, own = _launch_draft_and_touch_set(intent_file, root)
    decision = decide_admission(_launch_admission_context(args, root, draft), None, None, own=own)
    # why: no deadline, as in the launcher; a timed-out wait would only relaunch into the same refusal
    while not decision.admitted:
        if getattr(args, "no_wait_on_overlap", False):
            raise CliRefusal("\n".join(_refusal_lines(decision)))
        poll = getattr(args, "overlap_poll_seconds", 60)
        print("\n".join([*_refusal_lines(decision), f"waiting; polling every {poll} s"]), file=sys.stderr)
        sleep(poll)
        decision = decide_admission(_launch_admission_context(args, root, draft), None, None, own=own)
