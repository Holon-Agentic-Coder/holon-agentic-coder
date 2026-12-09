#!/usr/bin/env python3
import argparse
import contextlib
import dataclasses
import functools
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.agent_defaults import FALLBACK_AGENT, default_model_for
from sandbox_executor.agent_runner import get_runner, get_workspace_dir
from sandbox_executor.budgets import load_budgets
from sandbox_executor.entrypoint import review_loop_commit as _commit
from sandbox_executor.entrypoint import review_loop_prompt as _prompt
from sandbox_executor.entrypoint.rejected_attempt import (
    clear_rejected_attempts,
    load_rejected_attempt,
    previous_failure_section,
    read_saved_patch,
)
from sandbox_executor.entrypoint.resolver_doc_only import (
    _documentation_only_change,
    _register_untracked,
    _repo_wide_scan_tests,
)
from sandbox_executor.entrypoint.resolver_test_failure import resolver_test_verdict
from sandbox_executor.entrypoint.review_failure_detail import clear_full_output, with_short_summary
from sandbox_executor.entrypoint.review_loop_args import build_parser
from sandbox_executor.entrypoint.review_loop_commit import (
    _RESOLVER_PATHSPEC,
    CommitCallbacks,
    CommitOptions,
    _bounded_error_context,
    _intent_row,
)
from sandbox_executor.entrypoint.review_loop_prompt import (
    FindingDisposition,
    FindingRow,
    _build_resolver_prompt,
    _load_resolver_findings,
    _load_resolver_touch_set,
    deserialize_finding_dispositions,
    serialize_finding_disposition,
)
from sandbox_executor.entrypoint.review_markdown_gate import run_markdown_gate
from sandbox_executor.entrypoint.review_verification import (
    missing_tool_result,
    verification_error,
)
from sandbox_executor.entrypoint.uv_lock import LockfileMismatchError, check_lockfile, frozen_env
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.delta_review_forwarding import load_forwarded_decision
from sandbox_executor.flow.review.loop import run_review_loop
from sandbox_executor.flow.review.verdict import review_loop_approved, review_summary_lines
from sandbox_executor.flow.stage_conflicts import check_and_resolve_stage_conflicts
from sandbox_executor.ledger import generate_action_id, read_merged_rows, try_append_action_record
from sandbox_executor.module_budget_guard import with_module_budget_flag
from sandbox_executor.plan_artifact_format import format_own_plan_artifacts
from sandbox_executor.plan_paths import is_row_of_plan, plan_branch_of
from sandbox_executor.quota_park import (
    PARKED_QUOTA,
    RECORD_TIME_FORMAT,
    REVIEW_STAGE,
    ExhaustedRunner,
    QuotaStop,
    build_record,
    read_quota_stop,
    rendered_quota_cause,
)
from sandbox_executor.quota_park import PAYLOAD_KEY as QUOTA_PARK_KEY
from sandbox_executor.quota_step_down import PAYLOAD_KEY as STEP_DOWNS_KEY
from sandbox_executor.quota_step_down import step_down_for_quota
from sandbox_executor.redaction import redact_agent_secrets, redact_command
from sandbox_executor.ref_names import INTENT_SUFFIX
from sandbox_executor.resolver_result import RESOLVER_RESULT_MARKER, bounded_output_tail
from sandbox_executor.review_target import (
    ReviewTarget,
    ReviewTargetError,
    RunGh,
    is_pr_reference,
    resolve_review_target,
)
from sandbox_executor.turns import TurnResult, run_turn
from sandbox_executor.worktree_head import ReattachStatus, head_guard, reattach_branch

logger = logging.getLogger("holon.entrypoint.review_loop")

_FORBIDDEN_GIT_FLAGS = _commit._FORBIDDEN_GIT_FLAGS
_SEVERITY_ORDER = _commit._SEVERITY_ORDER
_assert_safe_git_args = _commit._assert_safe_git_args
_resolver_commit_message = _commit._resolver_commit_message
_read_json_payload = _prompt._read_json_payload
_parse_positive_int = _prompt._parse_positive_int
_parse_reviewers = _prompt._parse_reviewers
_parse_finding_row = _prompt._parse_finding_row
_parse_touch_set = _prompt._parse_touch_set
_touch_set_prompt_section = _prompt._touch_set_prompt_section


# why: git's own error messages can carry the GitHub token when a remote URL embeds it
def run_cmd(
    args: list[str],
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    print(f"Running: {redact_command(args)}", file=sys.stderr)
    try:
        result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    except OSError as exc:
        result = missing_tool_result(args, exc)
    if result.returncode != 0 and check:
        print(f"Command failed with code {result.returncode}", file=sys.stderr)
        if result.stdout:
            print(f"Stdout:\n{redact_agent_secrets(result.stdout)}", file=sys.stderr)
        if result.stderr:
            print(f"Stderr:\n{redact_agent_secrets(result.stderr)}", file=sys.stderr)
        sys.exit(result.returncode)
    return result


def _run_git_cmd(
    args: list[str], cwd: str | None = None, check: bool = False, **_: Any
) -> subprocess.CompletedProcess[str]:
    return run_cmd(["git", *args], cwd=cwd, check=check)


def _load_delta_request(context: FlowContext, repo_dir: str, rel_path: str | None) -> None:
    if rel_path and not load_forwarded_decision(context, repo_dir, rel_path):
        print(f"Ignoring --delta-request={rel_path}: not a valid scoped decision; reviewing in full.", file=sys.stderr)


class ReviewPreparationError(RuntimeError):
    def __init__(self, stage: str, detail: str) -> None:
        super().__init__(redact_agent_secrets(detail))
        self.stage = stage


def _resolve_target(repo_dir: str, raw: str, run_gh: RunGh | None = None) -> ReviewTarget:
    clean = raw.strip()
    if not clean or clean == "HEAD":
        raise ReviewPreparationError("resolve", "the container review needs a branch, PR number or PR URL target")
    if not is_pr_reference(clean):
        return ReviewTarget(raw=clean, head_branch=clean, head_sha="")
    try:
        return resolve_review_target(repo_dir, clean, run_gh=run_gh)
    except ReviewTargetError as exc:
        raise ReviewPreparationError("resolve", str(exc)) from exc


def _checked(args: list[str], repo_dir: str, stage: str) -> subprocess.CompletedProcess[str]:
    result = run_cmd(args, cwd=repo_dir, check=False)
    if result.returncode != 0:
        stderr = (result.stderr or "").strip() or f"exit code {result.returncode}"
        raise ReviewPreparationError(stage, f"{redact_command(args)} failed: {stderr}")
    return result


def _resolve_mounted_head_sha(repo_dir: str) -> str:
    run_cmd(["git", "config", "--global", "--add", "safe.directory", repo_dir], check=False)
    proc = run_cmd(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=repo_dir, check=False)
    sha = (proc.stdout or "").strip()
    if proc.returncode != 0 or not sha:
        stderr = (proc.stderr or "").strip()
        msg = f"mounted workspace at '{repo_dir}' is not a valid git commit"
        if stderr:
            msg += f": {stderr}"
        raise ReviewPreparationError("validate", msg)
    return sha


def _validate_checked_out_branch(repo_dir: str, target: ReviewTarget) -> None:
    if not target.head_branch:
        return
    branch_proc = run_cmd(["git", "symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, check=False)
    current_branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
    if not current_branch and not target.is_pr:
        outcome = reattach_branch(repo_dir, target.head_branch, run=_run_git_cmd)
        if outcome.status is not ReattachStatus.REATTACHED:
            raise ReviewPreparationError("validate", f"mounted workspace is on a detached HEAD: {outcome.message}")
        print(outcome.message, file=sys.stderr)
        current_branch = target.head_branch
    if current_branch and current_branch != target.head_branch:
        raise ReviewPreparationError(
            "validate",
            f"checked-out branch '{current_branch}' does not match target '{target.head_branch}'",
        )


# why: the host worktree is used in place, never cloned, fetched, reset or cleaned, so a crash loses no edit
def _validate_mounted_workspace(repo_dir: str, target: ReviewTarget) -> ReviewTarget:
    if not os.path.exists(repo_dir) or not os.path.isdir(repo_dir):
        raise ReviewPreparationError("validate", f"workspace directory '{repo_dir}' does not exist")
    sha = _resolve_mounted_head_sha(repo_dir)
    _validate_checked_out_branch(repo_dir, target)
    if target.head_sha and target.head_sha != sha:
        raise ReviewPreparationError(
            "validate",
            f"mounted workspace HEAD {sha} is not the review head {target.head_sha}; "
            "sync the host worktree with the branch before reviewing",
        )
    return dataclasses.replace(target, head_sha=sha)


def _record_preparation_failure(
    repo_dir: str, raw: str, stage: str, detail: str, ledger_file: str | None = None
) -> bool:
    ledger_dir = os.path.join(repo_dir, "holon-knowledge", "ledger")
    if ledger_file is None and not os.path.isdir(ledger_dir):
        return False
    record = {
        "action_id": generate_action_id("ACT-REV"),
        "execution_id": f"REV-PREP-{stage}-{int(datetime.now(UTC).timestamp())}",
        "action": f"Review Loop preparation ({stage}) failed for {raw}",
        "category": "code",
        "target": raw,
        "outcome": "failure",
        "entry_type": "action",
        "action_origin": "pr_review",
        "labels": ["review", "review-loop", "preparation"],
        "error_context": _bounded_error_context(detail),
        "created_at": datetime.now(UTC).isoformat(),
    }
    written = try_append_action_record(
        ledger_file or os.path.join(ledger_dir, "executions.jsonl"),
        record,
        label="Stage 4 review preparation failure",
        preserve_shape=True,
    )
    return written is not None


def _write_json_result_file(result_file: str | None, payload: dict[str, Any]) -> None:
    if not result_file:
        return
    try:
        with open(result_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    except OSError as exc:
        print(f"Warning: could not write result file '{result_file}': {exc}", file=sys.stderr)


def _fail_preparation(
    repo_dir: str,
    raw: str,
    error: ReviewPreparationError,
    json_output: bool,
    result_file: str | None = None,
) -> None:
    detail = _bounded_error_context(str(error))
    ledger_file = _SCRATCH_LEDGER if result_file else None
    if not _record_preparation_failure(repo_dir, raw, error.stage, detail, ledger_file):
        print(f"Review preparation failed ({error.stage}): {detail}", file=sys.stderr)
        print("No ledger row was written: the workspace has no holon-knowledge/ledger/ directory.", file=sys.stderr)
    result = {
        "target": raw,
        "consensus": {"approved": False, "status": "failed", "iterations": 0},
        "ensemble_verdict": "FAILED",
        "reviewers": [],
        "error": f"Review preparation failed ({error.stage}): {detail}",
    }
    _write_json_result_file(result_file, result)
    if json_output:
        print(json.dumps(result, indent=2))
    else:
        print("\n================== Holon Review Loop Summary ==================")
        print(f"  Target         : {raw}")
        print(f"  Stage          : {error.stage}")
        print(f"  Reason         : {detail}")
        print("  Consensus      : FAILED")
        print("===============================================================\n")
    sys.exit(1)


def _prepare_workspace(repo_dir: str, raw: str) -> ReviewTarget:
    target = _resolve_target(repo_dir, raw)
    return _validate_mounted_workspace(repo_dir, target)


# why: the host owns the canonical ledger and records a --result-file pass from that file, so writing it would duplicate
_SCRATCH_LEDGER = "/tmp/holon-review-executions.jsonl"
_PLANS_LEDGER_REL = "holon-knowledge/ledger/plans.jsonl"


def _verify_before_push(repo_dir: str, iteration: int | None = None) -> tuple[bool, bool, str | None]:
    try:
        lock_problem = check_lockfile(repo_dir)
    except LockfileMismatchError as exc:
        return False, False, f"Resolver pre-push verification failed: {_bounded_error_context(str(exc))}"
    if lock_problem:
        return False, False, f"Resolver pre-push verification could not run: {_bounded_error_context(lock_problem)}"
    lint_res = run_cmd(["uv", "run", "task", "lint"], cwd=repo_dir, env=frozen_env(cwd=repo_dir), check=False)
    if lint_res.returncode != 0:
        return False, False, verification_error("lint", lint_res, _bounded_error_context)
    markdown = run_markdown_gate(repo_dir, lambda args: run_cmd(args, cwd=repo_dir, check=False), _RESOLVER_PATHSPEC)
    if markdown.error:
        return False, False, f"Resolver pre-push markdown formatting failed: {_bounded_error_context(markdown.error)}"
    if markdown.formatted:
        logger.info("Resolver formatted Markdown files: %s", ", ".join(markdown.formatted))
    return _verify_tests(repo_dir, iteration)


def _verify_tests(repo_dir: str, iteration: int | None) -> tuple[bool, bool, str | None]:
    documentation = _documentation_only_change(repo_dir, run_cmd, _RESOLVER_PATHSPEC)
    test_env = with_short_summary(frozen_env(cwd=repo_dir))
    if documentation:
        logger.info(
            "Resolver pre-push: only documentation changed (%d); the full test suite is left to CI.", len(documentation)
        )
        scans = _repo_wide_scan_tests(repo_dir)
        if not scans:
            return True, True, None
        register_error = _register_untracked(repo_dir, run_cmd, _RESOLVER_PATHSPEC)
        if register_error:
            detail = _bounded_error_context(register_error)
            return True, False, f"Resolver pre-push could not register new files: {detail}"
        scan_res = run_cmd(["uv", "run", "pytest", "-q", *scans], cwd=repo_dir, env=test_env, check=False)
        if scan_res.returncode != 0:
            return True, False, verification_error("test", scan_res, _bounded_error_context)
        return True, True, None
    test_res = run_cmd(["uv", "run", "task", "test"], cwd=repo_dir, env=test_env, check=False)
    verdict = resolver_test_verdict(repo_dir, test_res) if test_res.returncode != 0 else None
    if verdict is not None and not verdict.cleared:
        error = verification_error("test", test_res, _bounded_error_context, workspace=repo_dir, iteration=iteration)
        return True, False, f"{error}\n{verdict.note}" if verdict.note else error
    if verdict is not None:
        logger.info("Resolver pre-push test failure cleared: %s", verdict.note)
    clear_full_output(repo_dir, "test")
    clear_rejected_attempts(repo_dir)
    return True, True, None


_USAGE_LIMIT = re.compile(r"session limit|usage limit|rate limit", re.IGNORECASE)


class ResolverTurnError(RuntimeError):
    def __init__(
        self,
        message: str,
        output_tail: str = "",
        *,
        quota_stop: QuotaStop | None = None,
        quota_cause: str | None = None,
    ) -> None:
        super().__init__(message)
        self.output_tail = output_tail
        self.quota_stop = quota_stop
        self.quota_cause = quota_cause


def _turn_result_of(outcome: Any, code: int) -> TurnResult:
    if isinstance(outcome, TurnResult):
        return outcome
    return TurnResult(
        returncode=code,
        stdout=getattr(outcome, "stdout", "") or "",
        stderr=getattr(outcome, "stderr", "") or "",
        breach=None,
    )


def _classify_resolver_turn_failure(code: int, outcome: Any, output: str) -> tuple[str, QuotaStop | None, str | None]:
    cause = rendered_quota_cause(_turn_result_of(outcome, code), datetime.now(UTC))
    if cause:
        label = f"exited with code {code} ({cause})"
        stop = read_quota_stop(label) or QuotaStop()
        if _USAGE_LIMIT.search(output):
            label = f"{label}: usage limit reached"
        return label, stop, cause
    if _USAGE_LIMIT.search(output):
        return f"exited with code {code} (quota): usage limit reached", QuotaStop(), "quota"
    return f"exited with code {code}", None, None


def _run_resolver_agent(
    repo_dir: str,
    agent_name: str,
    model_name: str,
    prompt: str,
    dispositions_path: str,
) -> list[dict[str, Any]]:
    os.makedirs(os.path.dirname(dispositions_path), exist_ok=True)
    runner = get_runner(agent_name)
    if hasattr(runner, "build_command") and callable(runner.build_command):
        cmd = runner.build_command(prompt, model_name)
    elif hasattr(runner, "compose_cmd") and callable(runner.compose_cmd):
        cmd = runner.compose_cmd(model_name, prompt)
    else:
        raise AttributeError(
            f"Runner for agent '{agent_name}' satisfies neither 'build_command' nor 'compose_cmd' contract"
        )
    # why: the HOLON_TURN_*_SECONDS budgets of the executor and planner apply to the resolver too
    outcome = run_turn(cmd, cwd=repo_dir, turn_budgets=load_budgets(os.environ).turn, watch_tree=repo_dir)
    # why: a failed turn decides nothing, so its exit code is checked before any dispositions file it left behind
    code = getattr(outcome, "returncode", getattr(outcome, "exit_code", 0))
    output = f"{getattr(outcome, 'stdout', '') or ''}\n{getattr(outcome, 'stderr', '') or ''}"
    breach = getattr(outcome, "breach", None)
    if breach is not None:  # why: a timed-out turn decides nothing, even when the runner exits 0 on SIGTERM
        raise ResolverTurnError(f"Resolver agent timed out: {breach}", bounded_output_tail(output))
    if code != 0:
        label, quota_stop, quota_cause = _classify_resolver_turn_failure(code, outcome, output)
        raise ResolverTurnError(
            f"Resolver agent {label}",
            bounded_output_tail(output),
            quota_stop=quota_stop,
            quota_cause=quota_cause,
        )
    with contextlib.suppress(OSError, ValueError), open(dispositions_path, encoding="utf-8") as f:
        parsed = json.load(f)
        if isinstance(parsed, dict) and isinstance(parsed.get("dispositions"), list):
            return parsed["dispositions"]
        if isinstance(parsed, list):
            return parsed
    raise ResolverTurnError("Resolver agent produced no usable output")


def _with_commit_callbacks[T](fn: Callable[..., T]) -> Callable[..., T]:
    # why: the callbacks resolve this module's globals per call, so a monkeypatched run_cmd or hook still applies
    @functools.wraps(fn)
    def bound(*args: Any, **kwargs: Any) -> T:
        callbacks = CommitCallbacks(
            run_cmd=run_cmd,
            verify_before_push=_verify_before_push,
            checked=_checked,
            format_own_plan_artifacts=format_own_plan_artifacts,
            restore_budget_config=_restore_budget_config,
            log_stderr=lambda message: print(message, file=sys.stderr),
        )
        return fn(*args, callbacks=callbacks, **kwargs)

    return bound


_worktree_changed_paths = _with_commit_callbacks(_commit._worktree_changed_paths)
_touch_set_commit_refusal = _with_commit_callbacks(_commit._touch_set_commit_refusal)
_reset_to_pre_resolver_head = _with_commit_callbacks(_commit._reset_to_pre_resolver_head)
_stage_and_commit_resolution = _with_commit_callbacks(_commit._stage_and_commit_resolution)
_restore_budget_config = _with_commit_callbacks(_commit._restore_budget_config)
_commit_resolution = _with_commit_callbacks(_commit._commit_resolution)


@dataclasses.dataclass(frozen=True)
class _ResolverTurnAttempt:
    raw_dispositions: list[dict[str, Any]]
    error: str | None
    output_tail: str
    quota_stop: QuotaStop | None = None


@dataclasses.dataclass
class _ResolverStepDownTarget:
    agent: str
    model: str
    log: Callable[[str], None] = dataclasses.field(default=lambda message: print(message, file=sys.stderr))


@dataclasses.dataclass(frozen=True)
class _ResolverRunOutcome:
    dispositions: tuple[FindingDisposition, ...]
    head_sha: str
    lint_ok: bool
    tests_ok: bool
    error: str | None
    output_tail: str
    quota_park: dict[str, Any] | None = None
    model_step_downs: tuple[dict[str, Any], ...] = ()


def _execute_resolver_turn(
    repo_dir: str,
    head_branch: str,
    iteration: int,
    prompt: str,
    agent_model: tuple[str, str],
) -> _ResolverTurnAttempt:
    dispositions_path = os.path.join(repo_dir, ".holon", "review", f"iter-{iteration}", "dispositions.json")
    agent_name, model_name = agent_model
    label = f"resolver turn (iteration {iteration})"
    error: str | None = None
    output_tail = ""
    quota_stop: QuotaStop | None = None
    raw_dispositions: list[dict[str, Any]] = []
    try:
        with head_guard(
            repo_dir,
            head_branch,
            label,
            lambda message: print(message, file=sys.stderr),
            run=_run_git_cmd,
        ) as guard:
            raw_dispositions = _run_resolver_agent(repo_dir, agent_name, model_name, prompt, dispositions_path)
    except Exception as exc:
        error = f"Resolver turn failed: {_bounded_error_context(str(exc))}"
        output_tail = getattr(exc, "output_tail", "")
        quota_stop = getattr(exc, "quota_stop", None)
    finally:
        if os.path.exists(dispositions_path):
            with contextlib.suppress(OSError):
                os.remove(dispositions_path)
    if error is None and guard.refused and guard.outcome:  # why: a commit off the branch would never be pushed
        error = f"Resolver turn moved HEAD off '{head_branch}': {guard.outcome.message}"
    return _ResolverTurnAttempt(raw_dispositions, error, output_tail, quota_stop)


def _run_resolver_with_step_down(
    repo_dir: str,
    head_branch: str,
    iteration: int,
    prompt: str,
    target: _ResolverStepDownTarget,
) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
    step_downs: list[dict[str, Any]] = []
    while True:
        attempt = _execute_resolver_turn(repo_dir, head_branch, iteration, prompt, (target.agent, target.model))
        if attempt.error is None or attempt.quota_stop is None:
            return attempt, None, step_downs
        exhausted = ExhaustedRunner(target.agent, target.model)
        record = step_down_for_quota(target, exhausted, attempt.quota_stop)
        if record is not None:
            step_downs.append(record)
            continue
        park = build_record(
            REVIEW_STAGE,
            exhausted,
            attempt.quota_stop,
            datetime.now(UTC).strftime(RECORD_TIME_FORMAT),
        )
        resume = f"resume after {park['resume_after']}" if park["resume_after"] else "no reset time was named"
        print(
            f"Stage {REVIEW_STAGE} {PARKED_QUOTA}: {park['exhausted_agent']} / {park['exhausted_model']} "
            f"is out of quota; {resume}.",
            file=sys.stderr,
        )
        return attempt, park, step_downs


def _build_resolver_outcome(
    args: argparse.Namespace,
    head_branch: str,
    repo_dir: str,
    findings: list[FindingRow],
    result: _ResolverRunOutcome,
) -> dict[str, Any]:
    exit_code = 0 if result.error is None else 1
    rejected = (
        load_rejected_attempt(repo_dir, args.iteration) if findings and not result.tests_ok and result.lint_ok else None
    )
    payload: dict[str, Any] = {
        RESOLVER_RESULT_MARKER: True,
        "target": args.target,
        "head_branch": head_branch,
        "iteration": args.iteration,
        "dispositions": [serialize_finding_disposition(item) for item in result.dispositions],
        "head_sha": result.head_sha,
        "lint_passed": result.lint_ok,
        "tests_passed": result.tests_ok,
        "error": result.error,
        "exit_code": exit_code,
        "output_tail": bounded_output_tail(result.output_tail or result.error),
        "rejected_patch": rejected.patch_path if rejected else None,
        "rejected_patch_text": read_saved_patch(repo_dir, rejected) if rejected else "",
        "failed_tests": list(rejected.failed_tests) if rejected else [],
        "test_summary": rejected.summary if rejected else None,
    }
    if result.quota_park is not None:
        payload[QUOTA_PARK_KEY] = result.quota_park
    if result.model_step_downs:
        payload[STEP_DOWNS_KEY] = list(result.model_step_downs)
    return payload


def _run_resolver_mode(
    args: argparse.Namespace,
    repo_dir: str,
    head_branch: str,
    agent_name: str,
    model_name: str,
) -> None:
    findings_source = args.findings_file or args.result_file
    findings, action_ids = _load_resolver_findings(findings_source)
    touch_set = _load_resolver_touch_set(findings_source)
    dispositions_path = os.path.join(repo_dir, ".holon", "review", f"iter-{args.iteration}", "dispositions.json")
    pre_resolver_head = (_checked(["git", "rev-parse", "HEAD"], repo_dir, "resolve").stdout or "").strip()
    intent_data = _intent_row(repo_dir, head_branch)
    with_module_budget_flag(os.environ, intent_data)

    raw_dispositions: list[dict[str, Any]] = []
    error: str | None = None
    output_tail = ""
    quota_park: dict[str, Any] | None = None
    step_downs: list[dict[str, Any]] = []
    if findings and not args.dry_run:
        prompt = _build_resolver_prompt(
            repo_dir, head_branch, args.iteration, findings, dispositions_path, touch_set=touch_set
        ) + previous_failure_section(repo_dir, pre_resolver_head)
        target = _ResolverStepDownTarget(agent=agent_name, model=model_name)
        attempt, quota_park, step_downs = _run_resolver_with_step_down(
            repo_dir, head_branch, args.iteration, prompt, target
        )
        raw_dispositions, error, output_tail = attempt.raw_dispositions, attempt.error, attempt.output_tail

    dispositions = deserialize_finding_dispositions(raw_dispositions, findings, action_ids)
    head_sha, lint_ok, tests_ok = pre_resolver_head, False, False
    try:
        if error is None and findings:
            options = CommitOptions(
                dry_run=args.dry_run,
                pre_resolver_head=pre_resolver_head,
                intent_data=intent_data,
                touch_set=touch_set,
            )
            dispositions, head_sha, lint_ok, tests_ok, error = _commit_resolution(
                repo_dir, head_branch, args.iteration, dispositions, options, pre_resolver_head=pre_resolver_head
            )
    except Exception as exc:
        # why: whatever escapes verification or commit, the host still gets a result with the error preserved
        error = f"Resolver verification or commit failed: {_bounded_error_context(str(exc))}"

    result = _ResolverRunOutcome(
        dispositions,
        head_sha,
        lint_ok,
        tests_ok,
        error,
        output_tail,
        quota_park=quota_park,
        model_step_downs=tuple(step_downs),
    )
    outcome = _build_resolver_outcome(args, head_branch, repo_dir, findings, result)
    _write_json_result_file(args.result_file, outcome)
    if args.json:
        print(json.dumps(outcome, indent=2))
    sys.exit(outcome["exit_code"])


def _resolve_plan_branch(repo_dir: str, head_branch: str) -> str | None:
    try:
        # why: keyed on the intent and plan id together, never the plan id alone
        if any(is_row_of_plan(d, head_branch) for d in read_merged_rows(os.path.join(repo_dir, _PLANS_LEDGER_REL))):
            return plan_branch_of(head_branch) + INTENT_SUFFIX
    except Exception as exc:
        logger.debug("Non-fatal error reading plans ledger: %s", exc)
    return None


def _build_review_context(
    args: argparse.Namespace, repo_dir: str, head_branch: str, agent_name: str, model_name: str
) -> FlowContext:
    intent_data = _intent_row(repo_dir, head_branch)
    with_module_budget_flag(os.environ, intent_data)
    review_scope_paths = [p.strip() for raw in (args.review_paths or []) for p in raw.split(",") if p.strip()]
    context = FlowContext(
        repo_dir=repo_dir,
        intent_data=intent_data,
        plan_branch=_resolve_plan_branch(repo_dir, head_branch),
        execution_branch=head_branch,
        agent=agent_name,
        model=model_name,
        dry_run=args.dry_run,
        skip_push=args.skip_push,
        max_review_iterations=args.max_iterations,
        token_reduce=args.token_reduce or args.mitm_web,
        mitm_web=args.mitm_web,
        review_scope_paths=review_scope_paths,
    )
    _load_delta_request(context, repo_dir, args.delta_request)
    return context


def _print_review_summary(target: str, max_iterations: int, loop_res: dict[str, Any], approved: bool) -> None:
    consensus = loop_res.get("consensus", {})
    ci = loop_res.get("ci_checks", {})
    print("\n================== Holon Review Loop Summary ==================")
    print(f"  Target         : {target}")
    print(f"  Iterations     : {consensus.get('iterations', 1)} / {loop_res.get('max_iterations', max_iterations)}")
    print(
        f"  CI Checks      : {ci.get('total', 0)} total, {ci.get('passed', 0)} passed, "
        f"{ci.get('failed', 0)} failed, {ci.get('pending', 0)} pending ({ci.get('source', 'unknown')})"
    )
    for line in review_summary_lines(loop_res):
        print(line)
    print(f"  Consensus      : {consensus.get('status', 'unknown').upper()}")
    if not approved and loop_res.get("error"):
        print(f"  Reason         : {_bounded_error_context(str(loop_res['error']))}")
    print("===============================================================\n")
    if approved:
        print(
            "[REVIEW APPROVED] Review Loop reached consensus approval; "
            "the PR is ready for the maintainer to merge (the flow never merges to main)."
        )
        print()


def main() -> None:
    _run_main()


def _run_main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.iteration < 1:
        parser.error(f"--iteration must be at least 1, got {args.iteration}.")

    # why: the host CLI always passes resolved values, so there is no harness detection inside the container
    agent_name = args.agent or args.pos_agent or FALLBACK_AGENT
    model_name = args.model or args.pos_model or default_model_for(agent_name)
    repo_dir = args.target_worktree or get_workspace_dir()
    os.makedirs(repo_dir, exist_ok=True)

    # why: fail closed before any consensus is computed
    try:
        review = _prepare_workspace(repo_dir, args.target)
    except ReviewPreparationError as exc:
        _fail_preparation(repo_dir, args.target, exc, args.json, result_file=args.result_file)
        return
    # why: a PR stays the loop target so mergeability, CI and posting address the PR; ledger lookups use its head branch
    loop_target = review.raw if review.is_pr else review.head_branch
    head_branch = review.head_branch

    check_and_resolve_stage_conflicts(repo_dir=repo_dir, target_branch="main", stage_name="review")
    if args.resolve:
        _run_resolver_mode(args, repo_dir, head_branch, agent_name, model_name)
        return

    context = _build_review_context(args, repo_dir, head_branch, agent_name, model_name)
    # why: a reviewer turn runs in the mounted worktree and may leave HEAD off the branch
    with head_guard(
        repo_dir,
        head_branch,
        f"reviewer ensemble (iteration {args.iteration})",
        lambda message: print(message, file=sys.stderr),
        _run_git_cmd,
    ):
        loop_res = run_review_loop(
            context=context,
            target=loop_target,
            max_iterations=args.max_iterations,
            ensemble_size=args.ensemble_size,
            auto_pr=args.auto_pr,
            dry_run=args.dry_run,
            skip_post=args.skip_post,
            defer_ci_settle=args.skip_post,
            first_iteration=args.iteration,
            ledger_file=_SCRATCH_LEDGER if args.result_file else None,
        )

    _write_json_result_file(args.result_file, loop_res)
    # why: exit 0 only for an APPROVED ensemble verdict whose consensus was approved and posted
    approved = review_loop_approved(loop_res)
    if args.json:
        print(json.dumps(loop_res, indent=2))
    else:
        _print_review_summary(args.target, args.max_iterations, loop_res, approved)
    sys.exit(0 if approved else 1)


if __name__ == "__main__":
    main()
