from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_failure_detail import gh_detail_lookup
from sandbox_executor.flow.github.ci_head_checks import CANCELLED_CONCLUSIONS
from sandbox_executor.flow.github.ci_wait import _notify_transitions, pending_check_names, wait_for_pending_ci
from sandbox_executor.flow.review import adjudication, carried_findings, fixed_run_failures
from sandbox_executor.flow.review.ci_failure_routing import DEFECT, NOISE_CLASSES
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.ci_noise_rerun import _dispatch as _rerun_run
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _apply_resolver_outcome, _ReviewLoopState, undisposed_findings
from sandbox_executor.flow.review.records import _SEVERITY_RANK
from sandbox_executor.flow.review.resolver import _push_resolver_head, _run_resolver_pass
from sandbox_executor.flow.review.resolver_normalize import ResolverInput, ResolverOutcome, _normalize_resolver_result
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

_FAILED_BUCKETS = ("fail", "cancel")
_WORKTREE_FAILURES = (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, LookupError)


@dataclass
class _Issue:
    issue_key: str
    findings: tuple[FindingRow, ...]
    check_name: str = ""
    outcome: ResolverOutcome = field(default_factory=ResolverOutcome)
    patch: str = ""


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


def _resolve_commit(cwd: str, ref: str) -> str:
    return run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=cwd).stdout.strip()


def _is_commit(repo_dir: str, sha: str) -> bool:
    if not repo_dir or not sha or not os.path.exists(os.path.join(repo_dir, ".git")):
        return False
    return run_git(["rev-parse", "--verify", f"{sha}^{{commit}}"], cwd=repo_dir, check=False).returncode == 0


def _create_worktree(repo_dir: str, base_sha: str, root: str, issue_key: str) -> str:
    if not _is_commit(repo_dir, base_sha):
        raise ValueError(f"base '{base_sha}' is not a commit of '{repo_dir}'")
    slug = "".join(ch if ch.isalnum() else "-" for ch in issue_key).strip("-")[:40] or "issue"
    path = tempfile.mkdtemp(prefix=f"wt-{slug}-", dir=root)
    run_git(["worktree", "add", "--detach", path, _resolve_commit(repo_dir, base_sha)], cwd=repo_dir)
    return path


def _remove_worktree(repo_dir: str, path: str) -> None:
    with contextlib.suppress(RuntimeError, OSError):
        run_git(["worktree", "remove", "--force", path], cwd=repo_dir, check=False)
    if path and os.path.exists(path):
        shutil.rmtree(path, ignore_errors=True)
    with contextlib.suppress(RuntimeError, OSError):
        run_git(["worktree", "prune"], cwd=repo_dir, check=False)


def _apply_patch(worktree: str, patch_text: str, snapshot: str) -> str:
    handle, patch_file = tempfile.mkstemp(prefix="holon-stream-", suffix=".diff")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(patch_text)
        # why: a failed --3way apply leaves conflict markers staged in the worktree, so the pre-patch snapshot is
        # why: restored and the failure raised; _consolidate then refuses to commit that dirtied worktree at all.
        if run_git(["apply", "--3way", patch_file], cwd=worktree, check=False).returncode != 0:
            run_git(["read-tree", "--reset", "-u", snapshot], cwd=worktree, check=False)
            run_git(["clean", "-fd"], cwd=worktree, check=False)
            raise ValueError("streaming patch did not apply cleanly")
        run_git(["add", "-A"], cwd=worktree)
        return run_git(["write-tree"], cwd=worktree).stdout.strip()
    finally:
        with contextlib.suppress(OSError):
            os.remove(patch_file)


def _advance_branch(repo_dir: str, branch: str, base_sha: str, new_sha: str) -> None:
    if not branch:
        return
    if run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, check=False).stdout.strip() == branch:
        run_git(["merge", "--ff-only", new_sha], cwd=repo_dir)
        return
    run_git(["update-ref", f"refs/heads/{branch}", new_sha, base_sha], cwd=repo_dir)


def _consolidated_message(iteration: int, ok: list[_Issue]) -> str:
    ids = ", ".join(dict.fromkeys(f.id for i in ok for f in i.findings if f.id)) or f"ITER-{iteration}"
    severities = [f.severity for i in ok for f in i.findings if f.severity] or ["nit"]
    worst = max(severities, key=lambda s: _SEVERITY_RANK.get(s, 1))
    return (
        f"fix(review): consolidate streaming resolver fixes {ids} (iteration {iteration})\n\n"
        f"Action-Origin: pr_review\nReview-Iteration: {iteration}\nReview-Finding-Ids: {ids}\n"
        f"Review-Severity: {worst}\n"
    )


def _consolidate(
    repo_dir: str, branch: str, base_sha: str, patches: list[tuple[str, str]], message: str
) -> tuple[str, tuple[str, ...], str | None]:
    if not _is_commit(repo_dir, base_sha):
        return base_sha, (), f"base '{base_sha}' is not a commit of '{repo_dir}'"
    expected = _resolve_commit(repo_dir, base_sha)
    root, worktree = tempfile.mkdtemp(prefix="holon-stream-merge-"), ""
    applied: list[str] = []
    try:
        worktree = _create_worktree(repo_dir, expected, root, "consolidate")
        snapshot = "HEAD"
        for key, text in patches:
            if not text.strip():
                continue
            snapshot = _apply_patch(worktree, text, snapshot)
            applied.append(key)
        if not run_git(["status", "--porcelain"], cwd=worktree).stdout.strip():
            return expected, tuple(applied), None
        run_git(["commit", "-m", message], cwd=worktree, env=_review_git_env(os.environ))
        new_sha = _resolve_commit(worktree, "HEAD")
        _advance_branch(repo_dir, branch, expected, new_sha)
        return new_sha, tuple(applied), None
    except _WORKTREE_FAILURES as exc:
        return expected, (), redact_agent_secrets(str(exc))
    finally:
        if worktree:
            _remove_worktree(repo_dir, worktree)
        shutil.rmtree(root, ignore_errors=True)


class _StreamingCoordinator:
    def __init__(self, cfg: _StreamingConfig) -> None:
        self._cfg = cfg
        self._lock, self._git_lock = threading.Lock(), threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._queued: list[_Issue] = []
        self._futures: dict[str, Any] = {}
        self._seen, self._rerun_ids = set(), set()
        self._entries: dict[str, dict[str, Any]] = {}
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
        patches = [(i.issue_key, i.patch) for i in ok if i.patch.strip()]
        branch = self._cfg.target.head_branch or str(self._cfg.context.execution_branch or "")
        message = _consolidated_message(self._cfg.iteration, ok)
        return _consolidate(self._cfg.context.target_worktree, branch, base, patches, message)

    def _record_fixed_run(self, settled: Mapping[str, Any], resolved: tuple[str, ...]) -> tuple[str, ...]:
        base = self._cfg.target.head_sha
        if settled.get("source") != fixed_run_failures.GITHUB_CLI_SOURCE or not base:
            return ()
        entries = list(self._entries.values())
        record = {"checks": entries, "handed": list(resolved), "pending": list(pending_check_names(dict(settled)))}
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

    def _pushed_outcome(
        self, ok: list[_Issue], head: str, applied: tuple[str, ...], pushed: bool, failure: str | None
    ) -> ResolverOutcome:
        dispositions = tuple(d for i in ok if i.issue_key in applied for d in i.outcome.dispositions)
        verified = all(i.outcome.tests_passed for i in ok) and failure is None
        return ResolverOutcome(
            dispositions=dispositions,
            head_sha=head,
            pushed=pushed,
            lint_passed=verified and all(i.outcome.lint_passed for i in ok),
            tests_passed=verified,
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
        rt.context, target, state.iteration, rt.ci_seams, rt.run_resolver_fn, state.finding_action_ids, rejected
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
    return True
