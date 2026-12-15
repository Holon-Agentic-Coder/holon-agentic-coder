from __future__ import annotations

import dataclasses
import functools
import os
import time
from collections.abc import Callable
from typing import Any

# why: only explicit sandbox signals (agent_defaults.SANDBOX_GUARD_VARS) count; the USER=holon heuristic is not trusted.
from sandbox_executor.agent_defaults import harness_detection_disabled
from sandbox_executor.budgets import load_budgets
from sandbox_executor.flow.constants import CI_REGISTRATION_POLL_SECONDS
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.ci_wait import CiWaitResult, is_pending_only, settle_pending_ci
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.github.pr_head import PR_HEAD_TIMEOUT_SECONDS
from sandbox_executor.flow.review import carried_findings, ledger_commit
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.head_test_evidence import _CI_WAIT_EXHAUSTED_KEY
from sandbox_executor.flow.review.local_tests import _ReviewTestGate
from sandbox_executor.flow.review.loop_finalize import _build_consensus_data as _build_consensus_data
from sandbox_executor.flow.review.loop_finalize import _build_loop_result as _build_loop_result
from sandbox_executor.flow.review.loop_finalize import _finalize_loop
from sandbox_executor.flow.review.loop_iteration import (
    _is_merged_pr_payload,
    _prepare_target_and_pr,
    _probe_closed_merge,
    _run_carried_pre_pass,
    _run_iteration_loop,
)
from sandbox_executor.flow.review.loop_runtime import _build_ci_seams, _LoopRuntime
from sandbox_executor.flow.review.loop_runtime import _build_iteration_action_record as _build_iteration_action_record
from sandbox_executor.flow.review.loop_runtime import _ConsensusMetadata as _ConsensusMetadata
from sandbox_executor.flow.review.loop_runtime import _LoopResultInputs as _LoopResultInputs
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.flow.review.resolver import DispositionRecorder
from sandbox_executor.flow.review.stall_guard import _stall_retry_refusal
from sandbox_executor.flow.review.verdict import _loop_status as _loop_status
from sandbox_executor.review_accounting import accounting_of
from sandbox_executor.review_ensemble import ReviewerResult, ReviewerStatus
from sandbox_executor.review_ensemble_parallel import DEFAULT_REVIEWER_CONCURRENCY


class _SettleSleepLedger:
    def __init__(self, inner_sleep: Callable[[float], None]) -> None:
        self._inner_sleep = inner_sleep
        self.slept = 0.0

    def sleep(self, seconds: float) -> None:
        self.slept += seconds
        self._inner_sleep(seconds)


class _SettledCiEvidenceGate:
    def __init__(self, gate: Any, ledger: _SettleSleepLedger, budget_seconds: float) -> None:
        self._gate = gate
        self._ledger = ledger
        self._budget_seconds = budget_seconds

    def __getattr__(self, name: str) -> Any:
        return getattr(self._gate, name)

    def evidence(self, ci_status: dict[str, Any], dry_run: bool | None = None) -> tuple[float | None, bool]:
        if self._ledger.slept >= self._budget_seconds:
            _stamp_spent_ci_bound(ci_status, dry_run)
        return self._gate.evidence(ci_status, dry_run=dry_run)


def _stamp_spent_ci_bound(ci_status: dict[str, Any], dry_run: bool | None) -> None:
    # why: a still-pending GitHub status after the wait bound means the host-run fallback must fire, not stage-3.
    if dry_run or ci_status.get("source") != "github_cli" or not ci_status.get("pending", 0):
        return
    ci_status[_CI_WAIT_EXHAUSTED_KEY] = True


@dataclasses.dataclass(frozen=True)
class _PendingCiSettlingSeams(CiInspectionInputs):
    ci_wait_context: FlowContext | None = None
    ci_wait_spent_heads: frozenset[str] = frozenset()
    # why: dataclasses.replace copies the wrapped probe forward, so the raw probe has to ride along untouched.
    unsettled_probe_ci: Callable[[], dict[str, Any]] | None = None
    ci_settle_ledger: _SettleSleepLedger | None = None

    def __post_init__(self) -> None:
        if self.ci_settle_ledger is None:
            self._track_settled_ci_wait()
        context = self.ci_wait_context
        if context is None or not self._leaves_pending_ci_unsettled():
            return
        raw_probe = self.unsettled_probe_ci or self.probe_ci
        object.__setattr__(self, "unsettled_probe_ci", raw_probe)
        object.__setattr__(self, "probe_ci", self._probe_that_settles_pending_ci(raw_probe, context))

    def _track_settled_ci_wait(self) -> None:
        ledger = _SettleSleepLedger(self.ci_policy.sleep)
        object.__setattr__(self, "ci_settle_ledger", ledger)
        object.__setattr__(self, "ci_policy", dataclasses.replace(self.ci_policy, sleep=ledger.sleep))
        object.__setattr__(
            self, "test_gate", _SettledCiEvidenceGate(self.test_gate, ledger, self.ci_policy.budget_seconds)
        )

    def _leaves_pending_ci_unsettled(self) -> bool:
        if self.ci_wait_context is None or self.defer_ci_settle:
            return False
        if self.effective_dry_run or self.missing_ref or self.infra_failed:
            return False
        # why: only the post-review gate settles pending CI on its own; the objection fast path and the dirty
        # why: fallback path probe once and would otherwise preempt GitHub CI with a host run.
        return self.reviewer_objected or self.is_dirty

    def _head_under_review(self) -> str:
        return str(self.test_gate._tester._head())

    def _pr_head_of_review_target(self) -> str | None:
        return self.github.pr_head_sha(self.review_target, timeout=PR_HEAD_TIMEOUT_SECONDS)

    def _probe_that_settles_pending_ci(
        self, raw_probe: Callable[[], dict[str, Any]], context: FlowContext
    ) -> Callable[[], dict[str, Any]]:
        def probe() -> dict[str, Any]:
            status = raw_probe()
            if not is_pending_only(status):
                return status
            target_head = self._pr_head_of_review_target()
            if not target_head or not _decides_this_head(
                target_head, self._head_under_review(), self.ci_wait_spent_heads
            ):
                return status
            if bool(self.ci_wait):
                return {**status, _CI_WAIT_EXHAUSTED_KEY: True}
            settled, waited = settle_pending_ci(context, raw_probe, status, self.ci_policy, False)
            if waited is not None:
                self._record_wait(waited, target_head, settled)
            return settled

        return probe

    def _record_wait(self, waited: CiWaitResult, target_head: str, settled: dict[str, Any]) -> None:
        if self.iteration_timer is not None:
            # why: the CI wait has its own budget, so it is not charged to the iteration.
            self.iteration_timer.credit(waited.waited_seconds)
        if waited.exhausted:
            object.__setattr__(self, "ci_wait_spent_heads", frozenset({*self.ci_wait_spent_heads, target_head}))
            # why: the post-review gate reads ci_wait to skip its own re-wait once this bound is spent.
            object.__setattr__(self, "ci_wait", waited)
            settled[_CI_WAIT_EXHAUSTED_KEY] = True


def _decides_this_head(target_head: str, review_head: str, spent_heads: frozenset[str]) -> bool:
    return target_head == review_head and target_head not in spent_heads


def _pending_ci_settling_seams(ci_seams: CiInspectionInputs, context: FlowContext) -> _PendingCiSettlingSeams:
    values = {entry.name: getattr(ci_seams, entry.name) for entry in dataclasses.fields(ci_seams)}
    return _PendingCiSettlingSeams(**values, ci_wait_context=context)


def _resolve_loop_github_and_target(
    context: FlowContext, target: str | None, github: GitForge | None
) -> tuple[str, dict[str, str], GitForge]:
    review_target = str(target or context.execution_branch or context.intent_branch or "HEAD").strip()
    proxy_env = dict(github.proxy_env or {}) if github is not None else review_proxy_env(context)
    resolved_github = github or GitHubAdapter(context.target_worktree, proxy_env)
    return review_target, proxy_env, resolved_github


def _probe_merged_pr(github: GitForge, branch: str) -> tuple[bool, int | None]:
    if not branch or not github.available:
        return False, None
    try:
        res = github.mergeability(branch)
    except (OSError, ValueError):
        return False, None
    data = parse_gh_json(res.stdout) if res.ok else None
    if isinstance(data, dict) and _is_merged_pr_payload(data):
        return True, data.get("number")
    if isinstance(data, dict) and str(data.get("state") or "").upper() == "CLOSED":
        return _probe_closed_merge(github, branch, data.get("number"))
    return False, None


def _merged_pr_result(
    review_target: str, iteration: int, last_label: int, pr_number: int | None, passes: int = 0
) -> dict[str, Any]:
    return {
        "target": review_target,
        "approved": True,
        "merged": True,
        "ready_for_maintainer_merge": False,
        "consensus": {
            "approved": True,
            "score": 1.0,
            "iterations": iteration,
            "passes": passes,
            "max_review_iterations": last_label,
            "status": "merged",
        },
        "halted_for_human": False,
        "human_merge_gate_enforced": False,
        "mergeability": {
            "mergeable": "UNKNOWN",
            "merge_state_status": "UNKNOWN",
            "is_dirty": False,
            "source": "github_cli",
            "pr_number": pr_number,
            "pr_state": "MERGED",
        },
        "ci_checks": {},
        "trailers": "",
        "total_iterations": iteration,
        "max_iterations": last_label,
        "findings": [],
        "severity": "clean",
        "reviewers": [],
        "posting": {"skipped": True, "reason": "pr_already_merged"},
        "pr": {
            "success": True,
            "skipped": True,
            "action": "merged",
            "reason": "pr_already_merged",
            "pr_number": pr_number,
            "state": "MERGED",
        },
    }


def _merged_pr_after_prepare(
    rt: _LoopRuntime, state: _ReviewLoopState, refused: dict[str, Any] | None
) -> dict[str, Any] | None:
    needs_probe = (
        refused is not None or state.pr_refusal_error is not None or bool(state.infra_error) or bool(state.carried_rows)
    )
    if rt.effective_dry_run or not needs_probe:
        return None
    is_merged, pr_number = _probe_merged_pr(rt.github, rt.review_target)
    if not is_merged:
        return None
    rt.context.log(f"[Review Loop] PR for '{rt.review_target}' is already merged; finishing review loop cleanly.")
    return _merged_pr_result(rt.review_target, state.first_label - 1, state.last_label, pr_number, passes=0)


def run_review_loop(  # noqa: PLR0913
    context: FlowContext,
    target: str | None = None,
    max_iterations: int = 25,
    ensemble_size: int = 3,
    auto_pr: bool = True,
    dry_run: bool = False,
    ci_registration_timeout: float | None = None,
    ci_poll_interval: float = CI_REGISTRATION_POLL_SECONDS,
    ci_wait_budget: float | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    *,
    run_ensemble_fn: Callable[..., list[ReviewerResult]] | None = None,
    run_resolver_fn: Callable[..., Any] | None = None,
    skip_post: bool = False,
    defer_ci_settle: bool = False,
    first_iteration: int = 1,
    ledger_file: str | None = None,
    github: GitForge | None = None,
    reviewer_concurrency: int = DEFAULT_REVIEWER_CONCURRENCY,
) -> dict[str, Any]:
    setattr(context, ledger_commit._SUPPRESS_COMMIT_ATTR, False)
    ledger_commit._set_review_push_batching(context, True)
    clock, sleep = clock or time.monotonic, sleep or time.sleep
    repo_dir, target_branch = context.target_worktree, context.intent_data.get("target_branch", "main")
    effective_dry_run = bool(dry_run or context.dry_run)
    review_target, proxy_env, github = _resolve_loop_github_and_target(context, target, github)
    pr_head = functools.partial(github.pr_head_sha, timeout=PR_HEAD_TIMEOUT_SECONDS)
    test_gate = _ReviewTestGate(context, repo_dir, target=review_target, pr_head=pr_head, proxy_env=proxy_env)
    _, tests_failed = test_gate.stage_3_evidence
    budget = max(1, max_iterations or context.max_review_iterations or 25)
    state = _ReviewLoopState.create(
        first_iteration, budget, tests_failed, review_target=review_target, target_branch=target_branch
    )
    exec_file = ledger_file or os.path.join(repo_dir, "holon-knowledge", "ledger", "executions.jsonl")
    ci_seams = _pending_ci_settling_seams(
        _build_ci_seams(
            (repo_dir, review_target, proxy_env, github, test_gate),
            (ci_registration_timeout, ci_poll_interval, ci_wait_budget, clock, sleep),
            defer_ci_settle,
        ),
        context,
    )
    recorder = DispositionRecorder(
        context,
        exec_file,
        review_target,
        state.finding_action_ids,
        state.recorded_disposition_keys,
        state.all_dispositions,
        effective_dry_run=effective_dry_run,
    )
    state.carried_rows, carried_ids = carried_findings.deserialize_carried(context.carried_review_findings)
    state.finding_action_ids.update(carried_ids)
    rt = _LoopRuntime(
        context,
        repo_dir,
        review_target,
        target_branch,
        effective_dry_run,
        github,
        proxy_env,
        test_gate,
        ci_seams,
        recorder,
        exec_file,
        run_ensemble_fn,
        run_resolver_fn,
        ensemble_size,
        (run_resolver_fn is not None) or (not harness_detection_disabled()),
        (run_ensemble_fn is not None) or (not harness_detection_disabled()),
        load_budgets(os.environ).stage_seconds("review_iteration"),
        clock,
        ("", ""),
        skip_post,
        auto_pr,
        reviewer_concurrency,
    )
    refused = _prepare_target_and_pr(rt, state)
    if (merged_res := _merged_pr_after_prepare(rt, state, refused)) is not None:
        return merged_res
    if refused is not None:
        return refused
    if (stall_refusal := _stall_retry_refusal(context, rt.repo_dir, state)) is not None:
        return stall_refusal
    _run_carried_pre_pass(rt, state)
    if (merged_exit := _run_iteration_loop(rt, state)) is not None:
        iteration, passes, pr_number = merged_exit
        return _merged_pr_result(rt.review_target, iteration, state.last_label, pr_number, passes=passes)
    return _finalize_loop(rt, state)


def _reviewers_objected(loop_res: dict[str, Any]) -> bool:
    return any(
        r.get("status") == str(ReviewerStatus.COMPLETED)
        and (r.get("verdict") != "APPROVED" or any((r.get("counts") or {}).values()))
        for r in loop_res.get("reviewers") or []
    )


def _review_window(context: FlowContext) -> tuple[int, int]:
    done = max(0, context.review_iterations_done)
    return done + 1, context.max_review_iterations - done


def _run_engine_review_loop(context: FlowContext, *, github: GitForge | None = None) -> dict[str, Any]:
    first_label, remaining = _review_window(context)
    if remaining <= 0:
        if not context.dry_run:
            review_target, _, resolved_github = _resolve_loop_github_and_target(
                context, context.execution_branch, github
            )
            is_merged, pr_number = _probe_merged_pr(resolved_github, review_target)
            if is_merged:
                context.log(f"[Review Loop] PR for '{review_target}' is already merged; finishing review loop cleanly.")
                merged_res = _merged_pr_result(
                    review_target, first_label - 1, context.max_review_iterations, pr_number, passes=0
                )
                merged_res["accounting"] = accounting_of(context)
                return merged_res
        err = (
            f"the review iteration budget ({context.max_review_iterations}) is exhausted after "
            f"{context.review_iterations_done} iteration(s)."
        )
        context.log(f"[Review Loop] Not dispatching: {err}")
        done = first_label - 1
        consensus = {"approved": False, "score": 0.0, "iterations": done, "passes": 0, "status": "failed"}
        return {"consensus": consensus, "total_iterations": done, "error": err, "accounting": accounting_of(context)}
    loop_res = run_review_loop(
        context=context,
        target=context.execution_branch,
        max_iterations=remaining,
        ensemble_size=context.review_ensemble_size,
        dry_run=context.dry_run,
        first_iteration=first_label,
        github=github,
    )
    context.review_iterations_done = max(context.review_iterations_done, int(loop_res.get("total_iterations") or 0))
    if "open_findings" in loop_res:
        context.carried_review_findings = list(loop_res["open_findings"])
    loop_res["accounting"] = accounting_of(context)
    return loop_res
