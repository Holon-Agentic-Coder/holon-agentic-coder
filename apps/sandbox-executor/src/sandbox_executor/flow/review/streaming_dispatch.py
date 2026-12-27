from __future__ import annotations

import functools
import shutil
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_early_end import _ending_with_refused_round
from sandbox_executor.flow.github.ci_failure_detail import gh_detail_lookup
from sandbox_executor.flow.github.ci_head_checks import CANCELLED_CONCLUSIONS
from sandbox_executor.flow.github.ci_wait import _notify_transitions, pending_checks_by_name, wait_for_pending_ci
from sandbox_executor.flow.review import adjudication, carried_findings, fixed_run_failures, local_tests
from sandbox_executor.flow.review import test_run_record as run_record
from sandbox_executor.flow.review.ci_failure_routing import DEFECT, NOISE_CLASSES
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.ci_noise_rerun import _dispatch as _rerun_run
from sandbox_executor.flow.review.consolidated_verification import (
    _ConsolidatedTreeVerdict,
    _TreeVerifier,
    _verify_consolidated_tree,
    _verify_targeted_tree,
)
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _apply_resolver_outcome, _ReviewLoopState, undisposed_findings
from sandbox_executor.flow.review.resolver import _push_resolver_head, _run_resolver_pass
from sandbox_executor.flow.review.resolver_normalize import ResolverInput, ResolverOutcome, _normalize_resolver_result
from sandbox_executor.flow.review.review_head import _followed_target

# why: the consolidation step lives in its own module, so streaming_dispatch re-exports the names callers already
# why: import from here; the redundant aliases keep the re-exported ones importable instead of unused.
from sandbox_executor.flow.review.streaming_consolidation import (
    _WORKTREE_FAILURES,
    _consolidate_with_verification,
    _consolidated_message,
    _ConsolidationRequest,
    _create_worktree,
    _is_commit,
    _Issue,
    _remove_worktree,
)
from sandbox_executor.flow.review.streaming_consolidation import (
    _advance_branch as _advance_branch,
)
from sandbox_executor.flow.review.streaming_consolidation import (
    _apply_patch as _apply_patch,
)
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

_FAILED_BUCKETS = ("fail", "cancel")


@dataclass(frozen=True)
class _StreamingConfig:
    context: FlowContext
    target: ReviewTarget
    iteration: int
    ci_inputs: CiInspectionInputs
    run_resolver_fn: Callable[..., Any] | None = None
    action_ids: Mapping[str, str] = field(default_factory=dict)
    rejected_findings: tuple[FindingDisposition, ...] = ()
    push_fn: Callable[[FlowContext, ReviewTarget, str, str | None], tuple[bool, str | None]] | None = None
    verify_fn: _TreeVerifier | None = None


class _VerdictRecorder:
    def __init__(self, verify: _TreeVerifier) -> None:
        self._verify = verify
        self.verdict: _ConsolidatedTreeVerdict | None = None

    def __call__(self, worktree: str) -> _ConsolidatedTreeVerdict:
        self.verdict = self._verify(worktree)
        return self.verdict


class _StreamingCoordinator:
    def __init__(self, cfg: _StreamingConfig) -> None:
        self._cfg = cfg
        self._lock, self._git_lock = threading.Lock(), threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._queued: list[_Issue] = []
        self._futures: dict[str, Any] = {}
        self._seen, self._rerun_ids = set(), set()
        self._entries: dict[str, dict[str, Any]] = {}
        self._recorder: _VerdictRecorder | None = None
        ci = cfg.ci_inputs
        self._detail = ci.detail_lookup or gh_detail_lookup(ci.repo_dir, ci.proxy_env)
        self._logs = ci.log_lookup or fixed_run_failures.gh_failed_log_lookup(ci.repo_dir, ci.proxy_env)
        self._root = tempfile.mkdtemp(prefix="holon-stream-wt-")

    def _submit(self, issue: _Issue) -> None:
        with self._lock:
            if issue.issue_key in self._seen:
                return
            self._seen.add(issue.issue_key)
            if self._executor is None:
                self._queued.append(issue)
            else:
                self._futures[issue.issue_key] = self._executor.submit(self._resolve_issue, issue)

    def submit_findings(self, rows: Sequence[FindingRow]) -> None:
        grouped: dict[str, list[FindingRow]] = {}
        for row in rows:
            grouped.setdefault(f"review:{row.path or row.id}", []).append(row)
        for key, group in grouped.items():
            self._submit(_Issue(key, tuple(group)))

    def _route_check(self, check: dict[str, Any]) -> None:
        entry = fixed_run_failures._check_entry(check, self._detail, self._logs)
        name = str(entry.get("name") or "")
        if not name:
            return
        with self._lock:
            self._entries[name] = entry
        if entry.get("classification") in NOISE_CLASSES:
            self._rerun_noise(entry)
            return
        carried = [fixed_run_failures._handover_finding(self._cfg.iteration, [dict(entry)])]
        rows = fixed_run_failures.deserialize_carried(carried)[0]
        self._submit(_Issue(f"ci:{name}", (rows[0],), name))

    def _rerun_noise(self, entry: Mapping[str, Any]) -> None:
        run_id = str(entry.get("run_id") or "")
        with self._lock:
            if not run_id or run_id in self._rerun_ids:
                return
            self._rerun_ids.add(run_id)
        _rerun_run(self._cfg.ci_inputs, run_id, str(entry.get("conclusion") or "").lower() in CANCELLED_CONCLUSIONS)
        self._cfg.context.log(f"[Review Loop] Streaming CI noise '{entry.get('name')}': rerunning run {run_id}.")

    def on_transition(self, finished: list[dict[str, Any]]) -> None:
        for check in finished:
            if str(check.get("bucket") or "").lower() in _FAILED_BUCKETS:
                self._route_check(check)

    def _resolve_issue(self, issue: _Issue) -> _Issue:
        cfg, base = self._cfg, self._cfg.target.head_sha
        worktree = ""
        try:
            if _is_commit(cfg.context.target_worktree, base):
                with self._git_lock:
                    worktree = _create_worktree(cfg.context.target_worktree, base, self._root, issue.issue_key)
            worker_ctx = replace(cfg.context, target_worktree=worktree or cfg.context.target_worktree, skip_push=True)
            run_record._join_recording_window(cfg.context, worker_ctx)
            resolver_input = ResolverInput(list(issue.findings), cfg.action_ids, tuple(cfg.rejected_findings))
            if cfg.run_resolver_fn is None or not worktree:
                issue.outcome = _run_resolver_pass(
                    worker_ctx, cfg.target, cfg.iteration, resolver_input, cfg.run_resolver_fn
                )
            else:
                raw = cfg.run_resolver_fn(
                    target=cfg.target,
                    iteration=cfg.iteration,
                    findings=list(issue.findings),
                    action_ids=dict(cfg.action_ids),
                    rejected_findings=list(cfg.rejected_findings),
                    worktree=worktree,
                )
                issue.outcome = _normalize_resolver_result(raw, cfg.target.head_sha, cfg.iteration, resolver_input)
            if worktree and issue.outcome.error is None:
                run_git(["add", "-A"], cwd=worktree)
                issue.patch = run_git(["diff", "--cached", "--binary", base], cwd=worktree).stdout
        except _WORKTREE_FAILURES as exc:
            issue.outcome = ResolverOutcome(head_sha=base, pushed=False, error=redact_agent_secrets(str(exc)))
        finally:
            if worktree:
                with self._git_lock:
                    _remove_worktree(cfg.context.target_worktree, worktree)
        return issue

    def _settle(self, initial: dict[str, Any]) -> dict[str, Any]:
        ci = self._cfg.ci_inputs
        if initial.get("source") != fixed_run_failures.GITHUB_CLI_SOURCE:
            return dict(initial)
        budget = min(ci.ci_policy.budget_seconds, fixed_run_failures.FIXED_RUN_SETTLE_BUDGET_SECONDS)
        policy = replace(ci.ci_policy, budget_seconds=budget, on_transition=self.on_transition)
        policy = _ending_with_refused_round(policy, self._cfg.context, self._cfg.iteration, self._futures)
        # why: stop_on_failure=False keeps fail-fast off, so a failed leg never cancels its pending siblings
        return wait_for_pending_ci(self._cfg.context, ci.probe_ci, initial, policy, stop_on_failure=False)[0]

    def run(self, initial_status: dict[str, Any], initial_findings: Sequence[FindingRow] = ()) -> tuple[Any, ...]:
        # why: the initial fan-out is another transition callback, so listener errors stay suppressed here too
        initial_checks = [check for check in initial_status.get("checks") or [] if isinstance(check, dict)]
        _notify_transitions(self.on_transition, initial_checks)
        self.submit_findings(initial_findings)
        try:
            with ThreadPoolExecutor(max_workers=4) as executor:
                with self._lock:
                    queued, self._queued, self._executor = list(self._queued), [], executor
                    self._futures.update({i.issue_key: executor.submit(self._resolve_issue, i) for i in queued})
                settled = self._settle(initial_status)
                return self._finalize(settled, [future.result() for future in list(self._futures.values())])
        finally:
            shutil.rmtree(self._root, ignore_errors=True)

    def _head_and_consolidation(self, ok: list[_Issue]) -> tuple[str, tuple[str, ...], str | None]:
        base = self._cfg.target.head_sha
        if not _is_commit(self._cfg.context.target_worktree, base):
            heads = [i.outcome.head_sha for i in ok if i.outcome.head_sha not in ("", base)]
            return heads[-1] if heads else base, tuple(i.issue_key for i in ok), None
        self._recorder = _VerdictRecorder(self._cfg.verify_fn) if self._cfg.verify_fn is not None else None
        branch = self._cfg.target.head_branch or str(self._cfg.context.execution_branch or "")
        request = _ConsolidationRequest(
            self._cfg.context.target_worktree,
            branch,
            base,
            [(i.issue_key, i.patch) for i in ok if i.patch.strip()],
            _consolidated_message(self._cfg.iteration, ok),
        )
        consolidated = _consolidate_with_verification(request, self._recorder)
        verdict = self._recorder.verdict if self._recorder is not None else None
        reported = verdict.reported_test_run() if verdict is not None else {}
        run = run_record._started_test_run(run_record._SOURCE_CONSOLIDATED_TREE, reported, self._cfg.iteration)
        run_record._note_test_run(self._cfg.context, run)
        if verdict is not None and not verdict.tests_measured:
            self._cfg.context.log(
                "[Review Loop] Consolidated tree: no targeted tests selected, so tests were not measured; "
                "merge-request CI runs every test."
            )
        return consolidated

    def _record_fixed_run(self, settled: Mapping[str, Any], resolved: tuple[str, ...]) -> tuple[str, ...]:
        base = self._cfg.target.head_sha
        if settled.get("source") != fixed_run_failures.GITHUB_CLI_SOURCE or not base:
            return ()
        entries = list(self._entries.values())
        record = {"checks": entries, "handed": list(resolved), "pending": list(pending_checks_by_name(dict(settled)))}
        record["recorded_at"] = datetime.now(UTC).strftime(fixed_run_failures.RECORDED_AT_FORMAT)
        fixed_run_failures._record_fixed_run(self._cfg.context, base, record)
        defects = (entry for entry in entries if entry.get("classification") == DEFECT and entry.get("name"))
        return tuple(str(entry["name"]) for entry in defects if entry["name"] not in resolved)

    def _push(self, head: str, error: str | None) -> tuple[bool, str | None]:
        if error or not head or head == self._cfg.target.head_sha:
            return False, None
        if self._cfg.push_fn is not None:
            return self._cfg.push_fn(self._cfg.context, self._cfg.target, head, error)
        return _push_resolver_head(self._cfg.context, self._cfg.target, head, None)

    def _verified_flags(self, ok: list[_Issue], failure: str | None) -> tuple[bool, bool]:
        verdict = self._recorder.verdict if self._recorder is not None else None
        if verdict is not None:
            return verdict.lint_passed and failure is None, verdict.tests_passed and failure is None
        verified = all(i.outcome.tests_passed for i in ok) and failure is None
        return verified and all(i.outcome.lint_passed for i in ok), verified

    def _pushed_outcome(
        self, ok: list[_Issue], head: str, applied: tuple[str, ...], pushed: bool, failure: str | None
    ) -> ResolverOutcome:
        dispositions = tuple(d for i in ok if i.issue_key in applied for d in i.outcome.dispositions)
        lint_passed, tests_passed = self._verified_flags(ok, failure)
        return ResolverOutcome(
            dispositions=dispositions,
            head_sha=head,
            pushed=pushed,
            lint_passed=lint_passed,
            tests_passed=tests_passed,
            error=failure,
            test_summary="; ".join(s for s in (i.outcome.test_summary for i in ok) if s) or None,
        )

    def _finalize(self, settled: dict[str, Any], issues: list[_Issue]) -> tuple[Any, ...]:
        ok = [issue for issue in issues if issue.outcome.error is None]
        head, applied, error = self._head_and_consolidation(ok)
        resolved = tuple(dict.fromkeys(i.check_name for i in ok if i.check_name and i.issue_key in applied))
        error = error or (next((i.outcome.error for i in issues if i.outcome.error), None) if not applied else None)
        pushed, push_error = self._push(head, error)
        outcome = self._pushed_outcome(ok, head, applied, pushed, error or push_error)
        unseen = self._record_fixed_run(settled, resolved)
        return outcome, settled, tuple(sorted(self._rerun_ids)), resolved, unseen


def _drop_streamed_ci_flake_observations(context: FlowContext, state: _ReviewLoopState, head_sha: str) -> None:
    rejected = (*state.all_dispositions, *state.rejected_history.values())
    flaked = [
        row
        for row in state.carried_rows
        if carried_findings._carried_ci_flake_cleared_on_newer_head((row,), state.last_ci_status, rejected)
    ]
    if not flaked:
        return
    flaked_ids = {row.id for row in flaked}
    # why: the streaming-continue path never rewrites iter_findings, so a leftover row would resurrect the flaked
    # why: finding in the next iteration's blocker merge and force CHANGES_REQUESTED after the clear
    state.carried_rows = [row for row in state.carried_rows if row.id not in flaked_ids]
    state.iter_findings = [row for row in state.iter_findings if row.id not in flaked_ids]
    state.pending_dispositions = tuple(d for d in state.pending_dispositions if d.id not in flaked_ids)
    checks = ", ".join(
        dict.fromkeys(name for row in flaked for name in carried_findings._CI_CHECK_IN_SUMMARY.findall(row.summary))
    )
    context.log(
        f"[Review Loop] Cleared carried CI flake findings {', '.join(sorted(flaked_ids))} as a non-blocking "
        f"flaky observation: checks {checks} passed on {head_sha[:8] or 'current head'} and the resolver could "
        "not reproduce the failure."
    )


def _consolidated_tree_verifier(context: FlowContext, findings: Sequence[FindingRow]) -> _TreeVerifier:
    if not context.targeted_review_tests:
        return _verify_consolidated_tree
    named = sorted({row.path for row in findings if row.path})
    # why: the consolidated commit is part of the branch diff, so its changed modules select tests here too.
    return functools.partial(
        _verify_targeted_tree,
        lambda tree: local_tests.run_measurement(tree, **local_tests._targeted_request(context, tree, named)),
    )


def _run_streaming_pass(rt: _LoopRuntime, state: _ReviewLoopState, actionable: Sequence[FindingRow]) -> bool:
    ci, target = state.last_ci_status, state.resolved_target
    if not rt.resolver_enabled or rt.effective_dry_run or target is None:
        return False
    if ci.get("source") != fixed_run_failures.GITHUB_CLI_SOURCE or int(ci.get("pending", 0) or 0) <= 0:
        return False
    if int(ci.get("failed", 0) or 0) <= 0 or not _is_commit(rt.repo_dir, target.head_sha or ""):
        return False
    # why: actionable alone would drop carried findings when carried_rows is recomputed against it below
    to_resolve = carried_findings.merge_findings(list(actionable), state.carried_rows)
    rejected = tuple(state.rejected_history.values())
    cfg = _StreamingConfig(
        rt.context,
        target := _followed_target(rt, state, target),
        state.iteration,
        rt.ci_seams,
        rt.run_resolver_fn,
        state.finding_action_ids,
        rejected,
        verify_fn=_consolidated_tree_verifier(rt.context, to_resolve),
    )
    outcome, settled, _rerun, _resolved, _unseen = _StreamingCoordinator(cfg).run(ci, to_resolve)
    state.last_ci_status = settled
    current_sha = target.head_sha or ""
    transition = _apply_resolver_outcome(state, outcome, to_resolve, current_sha)
    if transition.rejected_now:
        adjudication.record_nit_rejections(state.rejected_history, transition.rejected_now)
        rt.test_gate.accept_resolver_evidence(current_sha, transition.rejected_now)
    dispositions = (*transition.rejected_now, *transition.to_record)
    state.suppressed_ledger_records += rt.recorder.record(state.iteration, dispositions)
    if to_resolve:
        state.carried_rows = undisposed_findings(to_resolve, state.all_dispositions)
    _drop_streamed_ci_flake_observations(rt.context, state, current_sha)
    return True
