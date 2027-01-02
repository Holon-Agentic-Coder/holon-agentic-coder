from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from sandbox_executor.agent_runner import CONFLICT_RESOLVER_ROLE
from sandbox_executor.exit_errors import HolonExitError
from sandbox_executor.flow.conflict_resolver_attempt import (
    AttemptCheck,
    MergeSnapshot,
    check_attempt,
    discard_tampered,
    reset_attempt,
    save_attempt_diff,
    snapshot_merge,
    stage_resolution,
)
from sandbox_executor.flow.conflict_resolver_limit import _dispatch_after_failure, _SyncLimitState
from sandbox_executor.flow.conflict_resolver_tiers import tier_ladder
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.dispatch import _dispatch_role, _RolePlanLedgerEditError
from sandbox_executor.flow.limit_wait import LimitClock
from sandbox_executor.flow.review.test_run_record import (
    _SOURCE_CONFLICT_VERIFICATION,
    _note_test_run,
    _row_fields_outside_a_window,
    _started_test_run,
    _StartedTestRun,
)
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.flow.target_sync_branch import _checked_out_branch
from sandbox_executor.flow.target_sync_result import CodeResolution
from sandbox_executor.flow.test_evidence import _int
from sandbox_executor.last_test_run import KIND_CONFLICT_RESOLVER as _KIND_CONFLICT_RESOLVER
from sandbox_executor.last_test_run import SuiteRun, record_suite_run
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG, module_budget_change_authorised
from sandbox_executor.plan_ledger_agent_edit import (
    PLAN_LEDGER_AGENT_EDIT,
    plan_ledger_texts,
    plan_ledger_texts_edited,
    restore_plan_ledger_texts,
)
from sandbox_executor.plan_paths import plan_file_for_branch
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.turn_identity import active_turn_stage as _active_turn_stage

logger = logging.getLogger(__name__)

# why: the ledger row carries the test result, so it is redacted and capped.
TEST_RESULT_MAX_CHARS = 500
# why: the launcher mounts the result file here, and the host's input travels in the same file.
_CONTAINER_TRANSPORT = "/tmp/review_result.json"
_VERDICTS = frozenset({"resolved", "cannot_decide", "lint_failed", "tests_failed", "agent_failed"})


def _bounded(text: str) -> str:
    redacted = redact_agent_secrets(text).strip()
    return redacted if len(redacted) <= TEST_RESULT_MAX_CHARS else redacted[: TEST_RESULT_MAX_CHARS - 1] + "…"


def _transport_file(payload: dict[str, Any]) -> str:
    # why: outside the worktree so the transport file is never swept into the merge.
    tmp_dir = os.path.expanduser("~/.holon/tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="holon-conflict-resolver-", suffix=".json", dir=tmp_dir)
    try:
        # why: the container's unprivileged user writes its verdict into this file.
        os.fchmod(fd, 0o666)
        os.write(fd, json.dumps(payload, indent=2).encode("utf-8"))
    finally:
        os.close(fd)
    return path


def _read_verdict(path: str, exit_code: int) -> dict[str, Any]:
    data: Any = None
    with contextlib.suppress(OSError, ValueError), open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if exit_code != 0 or not isinstance(data, dict) or data.get("verdict") not in _VERDICTS:
        return {"verdict": "agent_failed", "reason": f"the container left no verdict (exit code {exit_code})"}
    return data


def _record_verdict_tests(verdict: Mapping[str, Any], head_sha: str, branch: str = "") -> None:
    failed = verdict.get("verdict") == "tests_failed"
    if not failed and verdict.get("test_exit") != 0:
        return
    reported = verdict.get("failing_tests")
    failing_ids = tuple(test for test in reported if isinstance(test, str)) if isinstance(reported, list) else ()
    # why: only the names cross from the container, so a targeted pass cannot say that it ran an earlier failed test.
    full_suite = verdict.get("test_mode") == "full"
    run = SuiteRun(_KIND_CONFLICT_RESOLVER, head_sha, head_sha, not failed, failing_ids, full_suite=full_suite)
    omitted = _int(verdict.get("failing_tests_omitted"), 0) or 0
    record_suite_run(replace(run, omitted=omitted, branch=branch))


def _describe(verdict: dict[str, Any], reason: str = "") -> str:
    failing = [str(test) for test in verdict.get("failing_tests") or []]
    parts = [str(verdict.get("verdict")), reason or str(verdict.get("reason") or "")]
    return "; ".join(part for part in (*parts, f"failed: {', '.join(failing)}" if failing else "") if part)


@dataclass(frozen=True)
class _Try:
    worktree: str
    paths: list[str]
    probe: TargetProbe
    tier: str
    number: int
    before: MergeSnapshot
    runs: list[_StartedTestRun] = field(default_factory=list)
    plan_ledger_before: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _ConflictCodeResolver:
    context: FlowContext
    targeted_tests: bool = False
    clock: LimitClock = field(default_factory=LimitClock)

    def __call__(self, worktree: str, code_paths: list[str], probe: TargetProbe) -> CodeResolution:
        if MODULE_BUDGET_CONFIG in code_paths and not module_budget_change_authorised(self.context.intent_data):
            return CodeResolution(resolved=False, tier="none", test_result="module budget file in conflict set")
        ladder = tier_ladder(self.context.agent, self.context.model)
        before = snapshot_merge(worktree)
        plan_ledger_before = plan_ledger_texts(worktree)
        limits = _SyncLimitState(self.context.agent, ladder, self.context.log, self.clock)
        tier: str | None = ladder[0]
        number = 0
        resolution = CodeResolution(resolved=False, tier=ladder[0])
        runs: list[_StartedTestRun] = []
        while tier is not None:
            number += 1
            limits.tried_tiers.add(tier)
            resolution, escalate = self._attempt(
                _Try(worktree, list(code_paths), probe, tier, number, before, runs, plan_ledger_before), limits
            )
            tier = limits.next_tier if escalate else None
        # why: the target_sync row is the only ledger row of a sync outside a review iteration, so it carries every
        # why: attempt that started a test run, resolved or not.
        return replace(resolution, **_row_fields_outside_a_window(self.context, runs))

    def _dispatch(self, attempt: _Try) -> dict[str, Any]:
        payload = {
            "paths": attempt.paths,
            "merge_base": attempt.probe.merge_base,
            "ours_sha": attempt.probe.head_sha,
            "theirs_sha": attempt.probe.target_sha,
            "target_ref": attempt.probe.target_ref,
            "intent": self.context.intent_data,
            "plan_path": plan_file_for_branch(self.context.plan_branch or ""),
            "tier": attempt.tier,
        }
        if self.targeted_tests:
            payload["targeted_tests"] = True
        if stage := _active_turn_stage():
            payload["stage"] = stage
        path = _transport_file(payload)
        args = [_CONTAINER_TRANSPORT, self.context.agent, attempt.tier, f"--result-file={_CONTAINER_TRANSPORT}"]
        try:
            tier_context = replace(self.context, model=attempt.tier)
            code = _dispatch_role(
                tier_context, CONFLICT_RESOLVER_ROLE, args, result_file=path, target_worktree=attempt.worktree
            )
            return _read_verdict(path, code)
        except _RolePlanLedgerEditError as exc:
            return {"verdict": "agent_failed", "reason": str(exc), "tampered": PLAN_LEDGER_AGENT_EDIT}
        except HolonExitError as exc:
            # why: a launcher abort is an environment failure, never the end of the flow.
            return {
                "verdict": "agent_failed",
                "reason": f"dispatch failed: launcher aborted with exit code {exc.exit_code}",
            }
        except Exception as exc:
            logger.warning("conflict resolver dispatch failed (%s)", type(exc).__name__)
            return {"verdict": "agent_failed", "reason": f"dispatch failed: {exc}"}
        finally:
            with contextlib.suppress(OSError):
                os.remove(path)

    def _attempt(self, attempt: _Try, limits: _SyncLimitState | None = None) -> tuple[CodeResolution, bool]:
        verdict = self._dispatch(attempt)
        _record_verdict_tests(verdict, attempt.probe.head_sha, _checked_out_branch(attempt.worktree))
        run = _started_test_run(_SOURCE_CONFLICT_VERIFICATION, verdict)
        _note_test_run(self.context, run)
        if run is not None:
            attempt.runs.append(run)
        check = check_attempt(attempt.worktree, attempt.paths, attempt.before)
        restored_by_host = verdict.get("tampered") == PLAN_LEDGER_AGENT_EDIT
        if restored_by_host or plan_ledger_texts_edited(
            attempt.plan_ledger_before, plan_ledger_texts(attempt.worktree)
        ):
            check = AttemptCheck(tampered=True, reason=PLAN_LEDGER_AGENT_EDIT)
        if check.tampered:
            restore_error = discard_tampered(attempt.worktree, attempt.before)
            restore_plan_ledger_texts(attempt.worktree, attempt.plan_ledger_before)
            detail = "; ".join(part for part in (f"tampered: {check.reason}", restore_error) if part)
            return CodeResolution(False, attempt.tier, attempt.number, _bounded(detail)), False
        if verdict["verdict"] == "resolved" and check.ok:
            error = stage_resolution(attempt.worktree, attempt.paths, check.test_edits)
            if error:
                return CodeResolution(False, attempt.tier, attempt.number, _bounded(f"staging failed: {error}")), False
            # why: a targeted verdict that started no test reports no test exit code, and that is never a pass.
            tested = "not measured" if self.targeted_tests and verdict.get("test_exit") is None else "passed"
            return CodeResolution(True, attempt.tier, attempt.number, tested, check.test_edits), False
        detail = _describe(verdict, f"rejected edits: {check.reason}" if not check.ok else "")
        label = f"{attempt.probe.target_sha[:12]}-attempt-{attempt.number}-{attempt.tier}"
        save_attempt_diff(attempt.worktree, [*attempt.paths, *check.test_edits], label)
        reset_error = reset_attempt(attempt.worktree, attempt.paths, check)
        self.context.log(f"Conflict resolver tier {attempt.tier} failed: {_bounded(detail)}")
        if reset_error:
            return CodeResolution(False, attempt.tier, attempt.number, _bounded(f"{detail}; {reset_error}")), False
        return self._failed_attempt(attempt, verdict, detail, limits)

    def _failed_attempt(
        self, attempt: _Try, verdict: dict[str, Any], detail: str, limits: _SyncLimitState | None
    ) -> tuple[CodeResolution, bool]:
        if limits is None:
            return CodeResolution(False, attempt.tier, attempt.number, _bounded(detail)), True
        next_dispatch = _dispatch_after_failure(limits, attempt.tier, verdict)
        limits.next_tier = next_dispatch.tier
        failed = CodeResolution(False, attempt.tier, attempt.number, _bounded(next_dispatch.halt_detail or detail))
        return failed, next_dispatch.tier is not None
