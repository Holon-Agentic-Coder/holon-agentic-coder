from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow import host_remote
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.dispatch import _dispatch_role, _RolePlanLedgerEditError
from sandbox_executor.flow.host_remote import push_commit, remote_error
from sandbox_executor.flow.review import ledger_commit
from sandbox_executor.flow.review.adjudication import (
    _lookup_introducing_action_id as _lookup_introducing_action_id,
)
from sandbox_executor.flow.review.container_agent import container_agent
from sandbox_executor.flow.review.ensemble import _ENGINE_PASSES_PER_DISPATCH
from sandbox_executor.flow.review.records import _bounded_error_context, record_review_action
from sandbox_executor.flow.review.resolver_failure_report import _report_resolver_test_failures
from sandbox_executor.flow.review.resolver_ledger_refusal import _resolver_commit_refusal
from sandbox_executor.flow.review.resolver_normalize import PushHook as PushHook
from sandbox_executor.flow.review.resolver_normalize import (
    ResolverInput as ResolverInput,
)
from sandbox_executor.flow.review.resolver_normalize import (
    ResolverOutcome as ResolverOutcome,
)
from sandbox_executor.flow.review.resolver_normalize import (
    _build_action_id_lookup,
    _normalize_resolver_result,
    landed_dispositions,
)
from sandbox_executor.flow.review.resolver_step_down import _adopt_container_step_downs
from sandbox_executor.flow.review.resolver_timing import _log_resolver_pass_timing
from sandbox_executor.flow.review.swallowed_review_failure import (
    _logged_resolver_dispatch_failure,
    _logged_resolver_run_failure,
)
from sandbox_executor.flow.review.sync_points import finalize_resolver_turn
from sandbox_executor.flow.review.targeted_local_tests import _resolver_test_summary
from sandbox_executor.flow.review.test_run_record import _SOURCE_RESOLVER_PRE_PUSH, _note_reported_test_runs
from sandbox_executor.flow_limits import no_fallback_payload_entry
from sandbox_executor.ledger import generate_action_id
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.module_budget_guard import budget_push_refusal
from sandbox_executor.resolver_evidence import OPEN, REJECTED, require_rejection_reason
from sandbox_executor.resolver_result import read_container_resolver_result
from sandbox_executor.review_finding_outcomes import renewed_answers
from sandbox_executor.review_report import (
    FindingDisposition,
    deserialize_finding_dispositions,
    finding_signature,
    serialize_finding_disposition,
    serialize_finding_for_resolver,
)
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.saved_fix_handover import remove_handover_after_pass

# why: refused_head_rollback reads this name, so a plans ledger edit is rolled back like a historical plans edit
_resolver_historical_plan_refusal = _resolver_commit_refusal


def _resolver_touch_set_refusal(context: FlowContext, base_sha: str, head_sha: str) -> str | None:
    # why: lazy import keeps entrypoint.review_loop from loading flow.stages at import time.
    from sandbox_executor.flow.stages.touch_set_guard import _resolver_commit_touch_set_refusal

    return _resolver_commit_touch_set_refusal(context, base_sha, head_sha)


def _deferrable_resolver_commits(context: FlowContext, target: ReviewTarget, head_sha: str) -> tuple[str, ...]:
    repo = context.target_worktree
    if not ledger_commit._can_batch_branch_push(context, target.head_branch) or not target.head_sha:
        return ()
    if not repo or not os.path.exists(os.path.join(repo, ".git")):
        return ()
    if host_remote._push_input_error(head_sha, target.head_branch, host_remote.DEFAULT_REMOTE):
        return ()
    if ledger_commit._verified_rev(repo, f"refs/heads/{target.head_branch}") != head_sha:
        return ()
    return ledger_commit._first_parent_commits(repo, target.head_sha, head_sha)


def _push_resolver_head(
    context: FlowContext, target: ReviewTarget, head_sha: str, container_error: str | None, hook: PushHook | None = None
) -> tuple[bool, str | None]:
    if container_error or not head_sha or head_sha == target.head_sha:
        return False, None
    guard_refusal = _resolver_touch_set_refusal(context, target.head_sha, head_sha) or _resolver_commit_refusal(
        context, target, target.head_sha, head_sha
    )
    if guard_refusal:
        return False, f"Resolver push failed: {guard_refusal}"
    if context.skip_push or not target.head_branch:
        return False, None
    refusal = budget_push_refusal(context.target_worktree, target.head_sha, head_sha, context.intent_data)
    if refusal:
        return False, f"Resolver push failed: {refusal}"
    if hook:
        hook(target.head_sha)
    if deferred := _deferrable_resolver_commits(context, target, head_sha):
        ledger_commit._record_approved_unpushed_head(context, *deferred)
        return True, None
    error = remote_error(push_commit, context.target_worktree, head_sha, target.head_branch)
    return error is None, None if error is None else f"Resolver push failed: {error}"


def _build_resolver_container_payload(
    context: FlowContext, target: ReviewTarget, iteration: int, resolver_input: ResolverInput
) -> dict[str, Any]:
    # why: lazy import keeps entrypoint.review_loop from loading flow.stages at import time.
    from sandbox_executor.flow.stages.touch_set_guard import _advisory_touch_set

    lookup = dict(resolver_input.action_ids or {})
    input_payload: dict[str, Any] = {
        "iteration": iteration,
        "target": target.raw,
        "head_branch": target.head_branch,
        "head_sha": target.head_sha,
        "findings": [
            serialize_finding_for_resolver(row, introduced_by_action_id=lookup.get(row.id))
            for row in resolver_input.findings
        ],
        "rejected_findings": [serialize_finding_disposition(item) for item in resolver_input.rejected_findings],
    }
    touch_set = _advisory_touch_set(context, head_ref=target.head_sha or None)
    if touch_set and touch_set.entries:
        input_payload["touch_set"] = [entry.path for entry in touch_set.entries]
    return {**input_payload, **no_fallback_payload_entry()}


def _read_json_result_file(result_file: str) -> dict[str, Any]:
    if not os.path.exists(result_file) or os.path.getsize(result_file) <= 0:
        return {}
    with contextlib.suppress(OSError, ValueError), open(result_file, encoding="utf-8") as f:
        loaded = json.load(f)
        if isinstance(loaded, dict):
            return loaded
    return {}


def _halt_on_plan_ledger_edit(
    context: FlowContext, target: ReviewTarget, findings: Sequence[Any], exc: _RolePlanLedgerEditError
) -> ResolverOutcome:
    # why: a blocked_on record keeps a relaunch on this head from re-dispatching the resolver after the edit.
    finding_ids = [row.id for row in findings]
    context.review_state["blocked_on"] = {"head_sha": target.head_sha, "finding_ids": finding_ids, "reason": str(exc)}
    return ResolverOutcome(
        head_sha=target.head_sha, pushed=False, lint_passed=False, tests_passed=False, error=f"Halted: {exc}"
    )


def _dispatch_review_resolver(
    context: FlowContext,
    target: ReviewTarget,
    iteration: int,
    resolver_input: ResolverInput,
) -> ResolverOutcome:
    tmp_dir = os.path.expanduser("~/.holon/tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    fd, result_file = tempfile.mkstemp(prefix="holon-resolve-result-", suffix=".json", dir=tmp_dir)
    try:
        os.fchmod(fd, 0o666)
    finally:
        os.close(fd)
    findings, lookup, hook = resolver_input.findings, dict(resolver_input.action_ids or {}), resolver_input.before_push
    input_payload = _build_resolver_container_payload(context, target, iteration, resolver_input)
    target_ref = target.raw or target.head_branch or "HEAD"
    container_args = [
        target_ref,
        container_agent(context),
        context.model or "inherit",
        "--resolve",
        f"--max-iterations={_ENGINE_PASSES_PER_DISPATCH}",
        f"--iteration={iteration}",
        "--no-auto-pr",
        "--skip-post",
        "--findings-file=/tmp/review_result.json",
        "--result-file=/tmp/review_result.json",
        "--json",
    ]
    if context.dry_run:
        container_args.append("--dry-run")

    try:
        with open(result_file, "w", encoding="utf-8") as f:
            json.dump(input_payload, f, indent=2)

        started = time.monotonic()
        exit_code = _dispatch_role(context, "review-loop", container_args, result_file=result_file)
        dispatched = time.monotonic()
        data = _read_json_result_file(result_file)
        _adopt_container_step_downs(context, data)

        # why: fail closed: a non-zero exit, or a file still holding the input payload, is a failed pass.
        parsed = read_container_resolver_result(data, exit_code, target.head_sha)
        _note_reported_test_runs(context, _SOURCE_RESOLVER_PRE_PUSH, parsed.test_run, iteration)
        tested_target = dataclasses.replace(target, head_sha=parsed.head_sha or target.head_sha)
        _report_resolver_test_failures(context, tested_target, iteration, parsed.test_run)
        pushed, push_error = _push_resolver_head(context, target, parsed.head_sha, parsed.error, hook)
        _log_resolver_pass_timing(context, iteration, started, dispatched)
        err = parsed.error or push_error
        # why: a failed pass carries no dispositions, so its findings stay open and no adjudication row is written.
        dispositions = () if err else deserialize_finding_dispositions(parsed.raw_dispositions, findings, lookup)
        return ResolverOutcome(
            dispositions=dispositions,
            head_sha=parsed.head_sha,
            pushed=pushed,
            lint_passed=parsed.lint_passed,
            tests_passed=parsed.tests_passed,
            error=err,
            rejected_patch=parsed.rejected_patch,
            rejected_patch_text=parsed.rejected_patch_text,
            failed_tests=parsed.failed_tests,
            test_summary=_resolver_test_summary(context, iteration, parsed.test_run, parsed.test_summary),
        )
    except _RolePlanLedgerEditError as exc:
        return _halt_on_plan_ledger_edit(context, target, findings, exc)
    except Exception as exc:
        return _logged_resolver_dispatch_failure(target.head_sha, exc)
    finally:
        with contextlib.suppress(OSError):
            os.remove(result_file)


def _has_ledger_reason(context: FlowContext, disp: FindingDisposition) -> bool:
    if disp.disposition != REJECTED:
        return True
    # why: a rejection without a stated reason must never reach the ledger; the finding stays open instead.
    try:
        require_rejection_reason(disp.rejection_reason)
    except ValueError as exc:
        context.log(f"[Review Loop] Refused {disp.id}: {exc}; the finding stays open.")
        return False
    return True


def _build_disposition_action_row(
    review_target: str, iteration: int, final_disp: FindingDisposition, intro_id: str | None
) -> dict[str, Any]:
    left_open = final_disp.disposition == OPEN
    outcome = "failure" if left_open or final_disp.rejection_reason == "no-convergence" else "success"
    detail = final_disp.rejection_reason or (final_disp.evidence if left_open else None)
    action_suffix = "left open (no evidenced adjudication)" if left_open else f"adjudicated: {final_disp.disposition}"
    return {
        "action_id": generate_action_id("ACT-RES"),
        "execution_id": f"REV-RES-{iteration}-{int(time.time())}",
        "action": f"Review Loop iteration {iteration} finding {final_disp.id} {action_suffix}",
        "category": "code",
        "target": review_target,
        "outcome": outcome,
        "entry_type": "action",
        "action_origin": "pr_review",
        "review_severity": (final_disp.severity if final_disp.severity in ("critical", "important", "nit") else None),
        "review_iteration": iteration,
        "review_finding_ids": [final_disp.id],
        "review_disposition": None if left_open else final_disp.disposition,
        "rejection_reason": final_disp.rejection_reason,
        "introduced_by_action_id": intro_id,
        "labels": ["review", "resolver", f"iteration-{iteration}"],
        "error_context": _bounded_error_context(detail) if detail else None,
        "created_at": utc_now_z(),
    }


@dataclass
class DispositionRecorder:
    context: FlowContext
    exec_file: str
    review_target: str
    finding_action_ids: Mapping[str, str]
    recorded_keys: set[tuple[str, str, int | None, str]]
    all_dispositions: list[FindingDisposition]
    effective_dry_run: bool = False

    def record(self, iteration: int, dispositions: Sequence[FindingDisposition]) -> int:
        suppressed = 0
        for disp in dispositions:
            sig = finding_signature(disp.severity, disp.path, disp.line, disp.summary)
            if sig in self.recorded_keys or not _has_ledger_reason(self.context, disp):
                self.all_dispositions[:] = renewed_answers(self.all_dispositions, disp)
                continue
            self.recorded_keys.add(sig)
            intro_id = (
                disp.introduced_by_action_id
                or self.finding_action_ids.get(disp.id)
                or self.finding_action_ids.get(str(sig))
            )
            final_disp = dataclasses.replace(disp, introduced_by_action_id=intro_id)
            self.all_dispositions.append(final_disp)
            if self.effective_dry_run:
                suppressed += 1
                continue
            res_row = _build_disposition_action_row(self.review_target, iteration, final_disp, intro_id)
            record_review_action(self.context, self.exec_file, res_row)
        return suppressed


def _enforce_resolver_touch_set(
    context: FlowContext, target: ReviewTarget, outcome: ResolverOutcome
) -> ResolverOutcome:
    if outcome.error or not outcome.head_sha or outcome.head_sha == target.head_sha:
        return outcome
    refusal = _resolver_touch_set_refusal(context, target.head_sha, outcome.head_sha) or _resolver_commit_refusal(
        context, target, target.head_sha, outcome.head_sha
    )
    if not refusal:
        return outcome
    return dataclasses.replace(outcome, pushed=False, dispositions=(), error=f"Resolver push failed: {refusal}")


def _run_resolver_pass(
    context: FlowContext,
    target: ReviewTarget,
    iteration: int,
    resolver_input: ResolverInput,
    run_resolver_fn: Callable[..., Any] | None,
) -> ResolverOutcome:
    lookup = _build_action_id_lookup(resolver_input.findings, resolver_input.action_ids)
    resolved_input = dataclasses.replace(resolver_input, action_ids=lookup)
    if run_resolver_fn is None:
        outcome = _dispatch_review_resolver(context, target, iteration, resolved_input)
        return dataclasses.replace(outcome, dispositions=landed_dispositions(outcome))
    try:
        raw = run_resolver_fn(
            target=target,
            iteration=iteration,
            findings=list(resolved_input.findings),
            action_ids=lookup,
            rejected_findings=list(resolved_input.rejected_findings),
        )
    except TypeError:
        raw = run_resolver_fn(list(resolved_input.findings), iteration)
    except Exception as exc:
        return _logged_resolver_run_failure(target.head_sha, exc)
    outcome = _normalize_resolver_result(raw, target.head_sha, iteration, resolved_input)
    return _enforce_resolver_touch_set(context, target, outcome)


def _invoke_resolver_pass(
    context: FlowContext, target: ReviewTarget, iteration: int, resolver_input: ResolverInput, run_resolver_fn: Any
) -> ResolverOutcome:
    outcome = _run_resolver_pass(context, target, iteration, resolver_input, run_resolver_fn)
    remove_handover_after_pass(context.repo_dir, outcome.error, context.dry_run)
    outcome = dataclasses.replace(outcome, dispositions=landed_dispositions(outcome))
    return finalize_resolver_turn(context, target, iteration, outcome)
