from __future__ import annotations

import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_early_end import _ending_with_refused_round
from sandbox_executor.flow.github.ci_failure_detail import gh_detail_lookup
from sandbox_executor.flow.github.ci_head_checks import CANCELLED_CONCLUSIONS
from sandbox_executor.flow.github.ci_wait import _notify_transitions, wait_for_pending_ci
from sandbox_executor.flow.review import (
    carried_findings,
    fixed_run_failures,
    streaming_drops,
    streaming_patches,
    streaming_singles,
)
from sandbox_executor.flow.review import test_run_record as run_record
from sandbox_executor.flow.review.ci_failure_routing import NOISE_CLASSES
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.ci_noise_rerun import _dispatch as _rerun_run
from sandbox_executor.flow.review.consolidated_verification import _TreeVerifier
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import _push_resolver_head, _run_resolver_pass
from sandbox_executor.flow.review.resolver_normalize import ResolverInput, ResolverOutcome, _normalize_resolver_result
from sandbox_executor.flow.review.review_head import _followed_target

# why: the consolidation step lives in its own module, so streaming_dispatch re-exports the names callers already
# why: import from here; the redundant aliases keep the re-exported ones importable instead of unused.
from sandbox_executor.flow.review.streaming_consolidation import (
    _WORKTREE_FAILURES,
    _build_consolidation_request,
    _consolidated_tree_verifier,
    _create_worktree,
    _is_commit,
    _Issue,
    _note_consolidated_verdict,
    _remove_worktree,
    _VerdictRecorder,
)
from sandbox_executor.flow.review.streaming_consolidation import (
    _advance_branch as _advance_branch,
)
from sandbox_executor.flow.review.streaming_consolidation import (
    _apply_patch as _apply_patch,
)
from sandbox_executor.flow.review.streaming_consolidation import (
    _consolidate_with_verification as _consolidate_with_verification,
)
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.saved_fix_handover import handover_waits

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
    single_verify_fn: streaming_singles._SingleVerifier | None = None
    combined_verify_fn: Callable[[str, tuple[str, ...]], Any] | None = None
    exec_file: str = ""
    review_target: str = ""


class _StreamingCoordinator:
    def __init__(self, cfg: _StreamingConfig) -> None:
        self._cfg = cfg
        self._lock, self._git_lock = threading.Lock(), threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._queued: list[_Issue] = []
        self._futures: dict[str, Any] = {}
        self._seen, self._rerun_ids = set(), set()
        self._entries: dict[str, dict[str, Any]] = {}
        self._claimed_tests: dict[str, _Issue] = {}
        self._issues: tuple[_Issue, ...] = ()
        self.dropped_patches: tuple[streaming_drops._DroppedPatch, ...] = ()
        self.dropped_findings: tuple[FindingRow, ...] = ()
        self._recorder: _VerdictRecorder | None = None
        ci = cfg.ci_inputs
        self._detail = ci.detail_lookup or gh_detail_lookup(ci.repo_dir, ci.proxy_env)
        self._logs = ci.log_lookup or fixed_run_failures.gh_failed_log_lookup(ci.repo_dir, ci.proxy_env)
        self._root = os.path.realpath(tempfile.mkdtemp(prefix="holon-stream-wt-"))

    def _enqueue_unlocked(self, issue: _Issue) -> bool:
        if issue.issue_key in self._seen:
            return False
        self._seen.add(issue.issue_key)
        if self._executor is None:
            self._queued.append(issue)
        else:
            self._futures[issue.issue_key] = self._executor.submit(self._resolve_issue, issue)
        return True

    def _submit(self, issue: _Issue) -> None:
        with self._lock:
            self._enqueue_unlocked(issue)

    def submit_findings(self, rows: Sequence[FindingRow]) -> None:
        grouped: dict[str, list[FindingRow]] = {}
        for row in rows:
            grouped.setdefault(f"review:{row.path or row.id}", []).append(row)
        for key, group in grouped.items():
            self._submit(_Issue(key, tuple(group)))

    def _submit_ci_group(self, group: list[dict[str, Any]]) -> None:
        with self._lock:
            attached, dispatch = streaming_patches._attach_claimed_checks(group, self._claimed_tests)
            for name, owner_keys in attached:
                self._cfg.context.log(
                    f"[Review Loop] Grouped CI check(s) {name} with resolver {', '.join(owner_keys)}."
                )
            if dispatch:
                key, d_names, ids, row = streaming_patches._ci_group_spec(self._cfg.iteration, dispatch, self._seen)
                issue = _Issue(key, (row,), d_names[0], check_names=d_names)
                if self._enqueue_unlocked(issue):
                    self._claimed_tests.update(dict.fromkeys(ids, issue))

    def _rerun_noise(self, entry: Mapping[str, Any]) -> None:
        run_id = str(entry.get("run_id") or "")
        with self._lock:
            if not run_id or run_id in self._rerun_ids:
                return
            self._rerun_ids.add(run_id)
        _rerun_run(self._cfg.ci_inputs, run_id, str(entry.get("conclusion") or "").lower() in CANCELLED_CONCLUSIONS)
        self._cfg.context.log(f"[Review Loop] Streaming CI noise '{entry.get('name')}': rerunning run {run_id}.")

    def on_transition(self, finished: list[dict[str, Any]]) -> None:
        defects: list[dict[str, Any]] = []
        for check in finished:
            if str(check.get("bucket") or "").lower() not in _FAILED_BUCKETS:
                continue
            entry = fixed_run_failures._check_entry(check, self._detail, self._logs)
            name = str(entry.get("name") or "")
            if not name:
                continue
            with self._lock:
                self._entries[name] = entry
            if entry.get("classification") in NOISE_CLASSES:
                self._rerun_noise(entry)
            else:
                defects.append(entry)
        for group in streaming_patches._group_ci_defect_entries(defects):
            self._submit_ci_group(group)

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
                allow_legacy = False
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
                allow_legacy = not streaming_patches._raw_supplied_dispositions(raw)
                issue.outcome = _normalize_resolver_result(raw, cfg.target.head_sha, cfg.iteration, resolver_input)
            patch, empty_reason = streaming_patches._extract_issue_patch(
                worktree, base, issue.outcome, allow_legacy_uncommitted=allow_legacy
            )
            issue.patch, issue.empty_reason = patch, empty_reason or ""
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
        empty_drops = streaming_drops._empty_drops_for(ok)
        self.dropped_patches = empty_drops
        if not _is_commit(self._cfg.context.target_worktree, base):
            heads = [i.outcome.head_sha for i in ok if i.outcome.head_sha not in ("", base)]
            return heads[-1] if heads else base, tuple(i.issue_key for i in ok if not i.empty_reason), None
        self._recorder = _VerdictRecorder(self._cfg.verify_fn) if self._cfg.verify_fn is not None else None
        collected_drops: list[streaming_drops._DroppedPatch] = []
        single_verify = self._cfg.single_verify_fn
        # why: legacy full-suite verification tests require no single-patch retry when targeted_review_tests is off.
        if single_verify is None and self._cfg.context.targeted_review_tests:
            single_verify = streaming_singles._single_patch_verifier(self._cfg.context, ok)
        request = _build_consolidation_request(self._cfg, ok, collected_drops, single_verify, self._issues)
        result = _consolidate_with_verification(request, self._recorder)
        self.dropped_patches = (*empty_drops, *collected_drops)
        verdict = self._recorder.verdict if self._recorder is not None else None
        _note_consolidated_verdict(self._cfg.context, self._cfg.iteration, verdict)
        return result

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
        self,
        ok: list[_Issue],
        head: str,
        dispositions: tuple[FindingDisposition, ...],
        pushed: bool,
        failure: str | None,
    ) -> ResolverOutcome:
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

    def _record_finalize_drops(
        self, issues: list[_Issue], ok: list[_Issue], applied: tuple[str, ...], push_result: tuple[bool, str | None]
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        cfg = self._cfg
        pushed, push_error = push_result
        in_git = _is_commit(cfg.context.target_worktree, cfg.target.head_sha)
        push_expected = in_git and not cfg.context.skip_push
        push_failed = bool(applied) and not pushed and (push_expected or bool(push_error))
        push_drops = streaming_drops._push_refused_drops_for(ok, applied, push_error) if push_failed else ()
        self.dropped_patches = (*self.dropped_patches, *streaming_drops._error_drops_for(issues), *push_drops)
        target_name = cfg.review_target or cfg.target.raw
        streaming_drops._log_dropped_patches(cfg.context, cfg.iteration, self.dropped_patches)
        streaming_drops._record_dropped_patches(
            cfg.context, cfg.exec_file, target_name, cfg.iteration, self.dropped_patches
        )
        landed = () if push_failed else applied
        return landed, {drop.issue_key: streaming_drops._format_drop_reason(drop) for drop in self.dropped_patches}

    def _finalize(self, settled: dict[str, Any], issues: list[_Issue]) -> tuple[Any, ...]:
        self._issues = tuple(issues)
        ok = [issue for issue in issues if issue.outcome.error is None]
        head, applied, err = self._head_and_consolidation(ok)
        first_err = next((i.outcome.error for i in issues if i.outcome.error), None) if not applied else None
        error = err or first_err
        pushed, push_error = self._push(head, error)
        landed, drop_by_key = self._record_finalize_drops(issues, ok, applied, (pushed, push_error))
        self.dropped_findings = streaming_patches._dropped_findings_for(issues, drop_by_key)
        dispositions = streaming_patches._outcome_dispositions(issues, landed, drop_by_key)
        resolved = streaming_patches._resolved_check_names(issues, landed)
        outcome = self._pushed_outcome(ok, head, dispositions, pushed, error or push_error)
        unseen = streaming_drops._record_streaming_fixed_run(
            self._cfg.context, self._cfg.target.head_sha, settled, list(self._entries.values()), resolved
        )
        return outcome, settled, tuple(sorted(self._rerun_ids)), resolved, unseen


def _run_streaming_pass(rt: _LoopRuntime, state: _ReviewLoopState, actionable: Sequence[FindingRow]) -> bool:
    ci, target = state.last_ci_status, state.resolved_target
    current_sha = target.head_sha or "" if target is not None else ""
    if (
        not rt.resolver_enabled
        or rt.effective_dry_run
        or target is None
        or ci.get("source") != fixed_run_failures.GITHUB_CLI_SOURCE
        or int(ci.get("pending", 0) or 0) <= 0
        or int(ci.get("failed", 0) or 0) <= 0
        or not _is_commit(rt.repo_dir, current_sha)
    ):
        return False
    if (saved_fix := handover_waits(rt.repo_dir)) or streaming_drops._use_single_resolver(rt.context, current_sha):
        rt.context.log(
            f"[Review Loop] Skipping streaming at iteration {state.iteration} "
            f"{'for the saved fix' if saved_fix else 'after a no-code round'}; running one resolver on the branch."
        )
        return False
    # why: actionable alone would drop carried findings when carried_rows is recomputed against it below
    to_resolve = carried_findings.merge_findings(list(actionable), state.carried_rows)
    cfg = _StreamingConfig(
        rt.context,
        target := _followed_target(rt, state, target),
        state.iteration,
        rt.ci_seams,
        rt.run_resolver_fn,
        state.finding_action_ids,
        tuple(state.rejected_history.values()),
        verify_fn=_consolidated_tree_verifier(rt.context, to_resolve),
        exec_file=getattr(rt, "exec_file", ""),
        review_target=getattr(rt, "review_target", target.raw),
    )
    coord = _StreamingCoordinator(cfg)
    outcome, settled, _rerun, _resolved, _unseen = coord.run(ci, to_resolve)
    state.last_ci_status = settled
    return streaming_drops._apply_streaming_pass_outcome(rt, state, to_resolve, coord, outcome)
