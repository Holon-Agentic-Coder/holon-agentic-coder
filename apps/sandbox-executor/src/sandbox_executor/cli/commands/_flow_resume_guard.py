from __future__ import annotations

import contextvars
import logging
import subprocess
import sys
import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import Any

from sandbox_executor.cli.commands._flow_pr_state import pr_merge_or_queued_state
from sandbox_executor.flow import FlowStage
from sandbox_executor.flow.github.ci_reverify import approved_head_of
from sandbox_executor.flow.process_reaper import reap_flow_run
from sandbox_executor.flow.review.acceptance_resume import acceptance_record_covers_head
from sandbox_executor.flow.review.approval_coverage import BOOKKEEPING, SAME_FINGERPRINT, SAME_HEAD, approval_covers
from sandbox_executor.flow.review.approval_revision import _AMENDED
from sandbox_executor.flow.review_restart import _AMENDED_AFTER_APPROVAL, _withdraw_uncounted_approval
from sandbox_executor.flow.stages.split_resume_stage import (
    _is_amended_split_parent,
    _refuse_unresumable_reviewed_children,
    _review_uncounted_children_again,
)
from sandbox_executor.github_rate_limit_wait import watcher_wait_scope

logger = logging.getLogger(__name__)

_GIT_TIMEOUT_SECONDS = 15
_JOIN_TIMEOUT_SECONDS = 5.0
_COVERED_METHODS = frozenset({SAME_HEAD, SAME_FINGERPRINT, BOOKKEEPING})
_STOP_STATES = frozenset({"merged", "queued"})


@dataclass(frozen=True)
class PrMergeStopResult:
    state: str
    branch: str
    reaped: bool = True


class PrMergeStopped(RuntimeError):
    def __init__(self, result: PrMergeStopResult) -> None:
        self.result = result
        super().__init__(f"Stopping flow rerun for branch {result.branch}: PR is already {result.state}.")


@dataclass(frozen=True)
class PrWatchHooks:
    state_reader: Callable[[str, str], str | None] | None = None
    reap_fn: Callable[[], None] | None = None
    wait_fn: Callable[[], None] | None = None
    on_stop: Callable[[PrMergeStopResult], None] | None = None


def _non_empty_str(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _candidate_reviewed_head(
    context: Any,
    review_state: Mapping[str, Any],
    delta: Mapping[str, Any],
) -> tuple[str | None, bool]:
    existing = _non_empty_str(delta.get("last_reviewed_head"))
    if existing:
        return existing, False
    gates = review_state.get("gates")
    diff_gate = gates.get("diff") if isinstance(gates, Mapping) else None
    if isinstance(diff_gate, Mapping) and diff_gate.get("approved") is True:
        diff_head = _non_empty_str(diff_gate.get("reviewed_head"))
        if diff_head:
            return diff_head, True
    if isinstance(getattr(context, "stage_results", None), Mapping):
        consensus_head = _non_empty_str(approved_head_of(context))
        if consensus_head:
            return consensus_head, True
    return None, False


def seed_last_reviewed_head(context: Any) -> str | None:
    review_state = getattr(context, "review_state", None)
    if not isinstance(review_state, dict):
        return None
    raw_delta = review_state.get("delta")
    delta_view: Mapping[str, Any] = raw_delta if isinstance(raw_delta, dict) else {}
    existing_last = _non_empty_str(delta_view.get("last_reviewed_head"))
    existing_anchor = _non_empty_str(delta_view.get("anchor_head"))
    if existing_last and existing_anchor:
        return existing_last
    head, from_approved = _candidate_reviewed_head(context, review_state, delta_view)
    if not head:
        return None
    delta = raw_delta if isinstance(raw_delta, dict) else {}
    review_state["delta"] = delta
    if not existing_last:
        delta["last_reviewed_head"] = head
    if not existing_anchor:
        delta["anchor_head"] = head
    chain = delta.get("scoped_chain")
    if isinstance(chain, bool) or not isinstance(chain, int):
        delta["scoped_chain"] = 0
    if from_approved and not isinstance(delta.get("last_critical"), bool):
        delta["last_critical"] = False
    return head


def judge_review_done_children(args: Any, context: Any) -> None:
    # why: a dry run starts no sub-intent and writes nothing, so it neither merges nor resets one
    if bool(getattr(args, "dry_run", False)) or not isinstance(getattr(context, "stage_results", None), Mapping):
        return
    _refuse_unresumable_reviewed_children(context)
    _review_uncounted_children_again(context)


def _git_rev_parse(repo_dir: str, ref: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", ref],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return _non_empty_str(proc.stdout) if proc.returncode == 0 else None


def _resolve_execution_head(
    repo_dir: str,
    branch: str,
    head_reader: Callable[[str, str], str | None] | None,
) -> str | None:
    if head_reader is not None:
        try:
            return _non_empty_str(head_reader(repo_dir, branch))
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
            logger.debug("Resume head lookup failed for %s (%s): %s", branch, type(exc).__name__, exc)
            return None
    return _git_rev_parse(repo_dir, f"refs/remotes/origin/{branch}") or _git_rev_parse(repo_dir, "HEAD")


def _emit_guard_notice(context: Any, message: str) -> None:
    logger.info("%s", message)
    log_fn = getattr(context, "log", None)
    if callable(log_fn):
        log_fn(message)
    print(message, file=sys.stderr)


def _switch_resume_stage(args: Any, context: Any, new_stage: str, reason: str) -> tuple[str, str]:
    args.from_stage = new_stage
    _emit_guard_notice(context, reason)
    return new_stage, reason


def _decide_covered_review_stage(
    args: Any, context: Any, head: str, coverage: Any, acceptance_covered: bool
) -> tuple[str | None, str | None]:
    how = getattr(coverage, "how", None)
    if not acceptance_covered:
        reason = f"Resume stage kept at review: head {head[:12]} ({how}) has no covering acceptance record."
        _emit_guard_notice(context, reason)
        return FlowStage.REVIEW.value, reason
    recorded = _non_empty_str(getattr(coverage, "recorded", None))
    fp_clause = f", fingerprint={recorded}" if recorded else ""
    reason = f"Resume stage switched from review to calibrate: head {head[:12]} is covered ({how}{fp_clause})."
    return _switch_resume_stage(args, context, FlowStage.CALIBRATE.value, reason)


def _calibrate_resume_stage(args: Any, context: Any, head: str, is_covered: bool) -> tuple[str | None, str | None]:
    if is_covered:
        return FlowStage.CALIBRATE.value, None
    reason = f"Resume stage switched from calibrate to review: head {head[:12]} has no covering acceptance record."
    return _switch_resume_stage(args, context, FlowStage.REVIEW.value, reason)


def _read_approval_coverage(
    context: Any, repo_dir: str, head: str, coverage_fn: Callable[[Any, str, str], Any] | None
) -> Any | None:
    try:
        coverage = (coverage_fn or approval_covers)(context, repo_dir, head)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        logger.debug("Resume approval coverage check failed for %s (%s): %s", head[:12], type(exc).__name__, exc)
        return None
    how = getattr(coverage, "how", None)
    if how == _AMENDED:
        _withdraw_uncounted_approval(context, _AMENDED_AFTER_APPROVAL)
    return coverage if getattr(coverage, "covers", False) is True and how in _COVERED_METHODS else None


def choose_resume_stage(
    args: Any,
    context: Any,
    *,
    head_reader: Callable[[str, str], str | None] | None = None,
    coverage_fn: Callable[[Any, str, str], Any] | None = None,
    acceptance_covered_fn: Callable[[Any, str, str], bool] | None = None,
) -> tuple[str | None, str | None]:
    current_stage, checkpoint = getattr(args, "from_stage", None), getattr(args, "checkpoint", None)
    exec_branch = _non_empty_str(getattr(context, "execution_branch", None))
    dry_run = bool(getattr(args, "dry_run", False) or getattr(context, "dry_run", False))
    eligible = current_stage in (FlowStage.REVIEW.value, FlowStage.CALIBRATE.value)
    if not checkpoint or dry_run or not exec_branch or not eligible or _is_amended_split_parent(context):
        return current_stage, None
    repo_dir = str(getattr(context, "target_worktree", None) or ".")
    head = _resolve_execution_head(repo_dir, exec_branch, head_reader)
    if not head:
        return current_stage, None
    check_acceptance = acceptance_covered_fn or acceptance_record_covers_head
    if current_stage == FlowStage.CALIBRATE.value:
        return _calibrate_resume_stage(args, context, head, check_acceptance(context, repo_dir, head))
    coverage = _read_approval_coverage(context, repo_dir, head, coverage_fn)
    if coverage is None:
        return current_stage, None
    return _decide_covered_review_stage(args, context, head, coverage, check_acceptance(context, repo_dir, head))


def _safe_pr_state(state_reader: Callable[[str, str], str | None], repo_dir: str, branch: str) -> str | None:
    try:
        return state_reader(repo_dir, branch)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, TypeError) as exc:
        logger.debug("PR watcher poll failed for %s (%s): %s", branch, type(exc).__name__, exc)
        return None


class _PrStopCoordinator:
    def __init__(self, branch: str, hooks: PrWatchHooks) -> None:
        self._branch = branch
        self._hooks = hooks
        self._reap_fn = hooks.reap_fn or reap_flow_run
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._pending: PrMergeStopResult | None = None
        self.result: PrMergeStopResult | None = None

    @property
    def triggered(self) -> bool:
        with self._lock:
            return self._pending is not None

    def wait_if_triggered(self) -> PrMergeStopResult | None:
        if not self.triggered:
            return None
        self._done.wait()
        return self.result

    def trigger(self, state: str) -> PrMergeStopResult:
        with self._lock:
            if self._pending is not None:
                existing = self._pending
                already_started = True
            else:
                existing = PrMergeStopResult(state=state, branch=self._branch, reaped=True)
                self._pending = existing
                already_started = False
        if already_started:
            self._done.wait()
            return self.result or existing
        try:
            self._reap_fn()
            if self._hooks.wait_fn is not None:
                self._hooks.wait_fn()
            with self._lock:
                self.result = existing
            if self._hooks.on_stop is not None:
                self._hooks.on_stop(existing)
            return existing
        finally:
            with self._lock:
                if self.result is None:
                    self.result = existing
            self._done.set()


class _PrWatchContext:
    def __init__(self, repo_dir: str, branch: str, poll_seconds: float, hooks: PrWatchHooks | None) -> None:
        self._repo_dir = repo_dir
        self._branch = branch
        self._poll_seconds = poll_seconds
        active = hooks or PrWatchHooks()
        self._state_reader = active.state_reader or pr_merge_or_queued_state
        self._coordinator = _PrStopCoordinator(branch, active)
        self._stop_event = threading.Event()
        self._watcher: threading.Thread | None = None

    def _poll_loop(self) -> None:
        with watcher_wait_scope(self._stop_event):
            while not self._stop_event.wait(self._poll_seconds):
                state = _safe_pr_state(self._state_reader, self._repo_dir, self._branch)
                if state in _STOP_STATES:
                    self._coordinator.trigger(state)
                    self._stop_event.set()
                    return

    def __enter__(self) -> threading.Event:
        initial_state = _safe_pr_state(self._state_reader, self._repo_dir, self._branch)
        if initial_state in _STOP_STATES:
            raise PrMergeStopped(self._coordinator.trigger(initial_state))
        started_context = contextvars.copy_context()
        self._watcher = threading.Thread(
            target=started_context.run, args=(self._poll_loop,), name=f"holon-pr-watch-{self._branch}", daemon=True
        )
        self._watcher.start()
        return self._stop_event

    def __exit__(self, exc_type: type[BaseException] | None, exc_val: BaseException | None, _exc_tb: Any) -> None:
        self._stop_event.set()
        if self._watcher is not None:
            self._watcher.join(timeout=_JOIN_TIMEOUT_SECONDS)
            if self._coordinator.wait_if_triggered() is not None:
                self._watcher.join(timeout=_JOIN_TIMEOUT_SECONDS)
        if exc_type is not None and not issubclass(exc_type, Exception):
            return
        if self._coordinator.result is not None:
            raise PrMergeStopped(self._coordinator.result) from exc_val


def watch_pr_while_running(
    repo_dir: str,
    branch: str,
    *,
    poll_seconds: float = 60.0,
    hooks: PrWatchHooks | None = None,
) -> AbstractContextManager[threading.Event]:
    return _PrWatchContext(repo_dir, branch, poll_seconds, hooks)


@contextmanager
def pr_watch_scope(
    args: Any,
    context: Any,
    *,
    poll_seconds: float = 60.0,
    hooks: PrWatchHooks | None = None,
) -> Generator[threading.Event | None]:
    checkpoint = getattr(args, "checkpoint", None)
    dry_run = bool(getattr(args, "dry_run", False) or getattr(context, "dry_run", False))
    branch = _non_empty_str(getattr(context, "execution_branch", None))
    if not checkpoint or dry_run or not branch:
        yield None
        return
    repo_dir = str(getattr(context, "target_worktree", None) or ".")
    with watch_pr_while_running(repo_dir, branch, poll_seconds=poll_seconds, hooks=hooks) as stop_event:
        yield stop_event
