from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.configuration_read_retry import ConfigurationUnreadableError, run_with_configuration_retry
from sandbox_executor.entrypoint.review_loop_commit import RunCmd, _bounded_error_context
from sandbox_executor.entrypoint.review_verification import missing_tool_result
from sandbox_executor.git_object_retry import run_completed_with_object_retry
from sandbox_executor.git_retry_state import subprocess_probe
from sandbox_executor.ledger import generate_action_id, try_append_action_record
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.redaction import redact_agent_secrets, redact_command
from sandbox_executor.resolver_result import PREPARATION_FAILED
from sandbox_executor.review_target import (
    ReviewTarget,
    ReviewTargetError,
    RunGh,
    is_pr_reference,
    resolve_review_target,
)
from sandbox_executor.worktree_head import (
    GitRunner,
    ReattachOutcome,
    ReattachStatus,
    read_head_state,
    reattach_branch,
    stale_resolver_worktree,
)


# why: git's own error messages can carry the GitHub token when a remote URL embeds it
def run_cmd(
    args: list[str],
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    print(f"Running: {redact_command(args)}", file=sys.stderr)
    result = run_completed_with_object_retry(args, lambda: _run_once(args, cwd, env), subprocess_probe(cwd, env))
    if result.returncode != 0 and check:
        print(f"Command failed with code {result.returncode}", file=sys.stderr)
        if result.stdout:
            print(f"Stdout:\n{redact_agent_secrets(result.stdout)}", file=sys.stderr)
        if result.stderr:
            print(f"Stderr:\n{redact_agent_secrets(result.stderr)}", file=sys.stderr)
        sys.exit(result.returncode)
    return result


def _run_once(args: list[str], cwd: str | None, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    except OSError as exc:
        return missing_tool_result(args, exc)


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


def _checked(
    args: list[str], repo_dir: str, stage: str, run_cmd_fn: RunCmd | None = None
) -> subprocess.CompletedProcess[str]:
    result = (run_cmd_fn or run_cmd)(args, cwd=repo_dir, check=False)
    if result.returncode != 0:
        stderr = (result.stderr or "").strip() or f"exit code {result.returncode}"
        raise ReviewPreparationError(stage, f"{redact_command(args)} failed: {stderr}")
    return result


def _resolve_mounted_head_sha(repo_dir: str, run_cmd_fn: RunCmd | None = None) -> str:
    runner = run_cmd_fn or run_cmd
    runner(["git", "config", "--global", "--add", "safe.directory", repo_dir], check=False)
    proc = runner(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=repo_dir, check=False)
    sha = (proc.stdout or "").strip()
    if proc.returncode != 0 or not sha:
        stderr = (proc.stderr or "").strip()
        msg = f"mounted workspace at '{repo_dir}' is not a valid git commit"
        if stderr:
            msg += f": {stderr}"
        raise ReviewPreparationError("validate", msg)
    return sha


def _git_runner(runner: RunCmd) -> GitRunner:
    return lambda args, **kwargs: runner(["git", *args], check=kwargs.pop("check", False), **kwargs)


def _stay_detached_at_review_head(repo_dir: str, branch: str, outcome: ReattachOutcome, git: GitRunner) -> None:
    state = read_head_state(repo_dir, branch, git)
    if not state.detached_at_tip:
        raise ReviewPreparationError(
            "validate",
            f"mounted workspace is on a detached HEAD {state.sha[:12]} that is not the tip of '{branch}', and "
            f"{outcome.message}",
        )
    print(outcome.message, file=sys.stderr)


def _validate_checked_out_branch(repo_dir: str, target: ReviewTarget, run_cmd_fn: RunCmd | None = None) -> None:
    runner = run_cmd_fn or run_cmd
    if not target.head_branch:
        return
    branch_proc = runner(["git", "symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, check=False)
    current_branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
    if not current_branch and not target.is_pr:
        git = _git_runner(runner)
        outcome = reattach_branch(repo_dir, target.head_branch, run=git)
        if outcome.held_by:
            _stay_detached_at_review_head(repo_dir, target.head_branch, outcome, git)
            return
        if outcome.status is not ReattachStatus.REATTACHED:
            detail = stale_resolver_worktree(repo_dir, target.head_branch, git) or outcome.message
            raise ReviewPreparationError("validate", f"mounted workspace is on a detached HEAD: {detail}")
        print(outcome.message, file=sys.stderr)
        current_branch = target.head_branch
    if current_branch and current_branch != target.head_branch:
        raise ReviewPreparationError(
            "validate",
            f"checked-out branch '{current_branch}' does not match target '{target.head_branch}'",
        )


# why: the host worktree is used in place, never cloned, fetched, reset or cleaned, so a crash loses no edit
def _validate_mounted_workspace(repo_dir: str, target: ReviewTarget, run_cmd_fn: RunCmd | None = None) -> ReviewTarget:
    if not os.path.exists(repo_dir) or not os.path.isdir(repo_dir):
        raise ReviewPreparationError("validate", f"workspace directory '{repo_dir}' does not exist")
    sha = _resolve_mounted_head_sha(repo_dir, run_cmd_fn)
    _validate_checked_out_branch(repo_dir, target, run_cmd_fn)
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
        "created_at": utc_now_z(),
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
        print(f"{PREPARATION_FAILED} ({error.stage}): {detail}", file=sys.stderr)
        print("No ledger row was written: the workspace has no holon-knowledge/ledger/ directory.", file=sys.stderr)
    result = {
        "target": raw,
        "consensus": {"approved": False, "status": "failed", "iterations": 0},
        "ensemble_verdict": "FAILED",
        "reviewers": [],
        "error": f"{PREPARATION_FAILED} ({error.stage}): {detail}",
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


def _prepare_workspace(repo_dir: str, raw: str, run_cmd_fn: RunCmd | None = None) -> ReviewTarget:
    target = _resolve_target(repo_dir, raw)
    runner = run_cmd_fn or run_cmd
    try:
        return _validate_mounted_workspace(
            repo_dir, target, lambda args, **options: run_with_configuration_retry(lambda: runner(args, **options))
        )
    except ConfigurationUnreadableError as exc:
        raise ReviewPreparationError(
            "validate", f"mounted workspace at '{repo_dir}' could not be checked: {exc}"
        ) from exc


# why: the host owns the canonical ledger and records a --result-file pass from that file, so writing it would duplicate
_SCRATCH_LEDGER = "/tmp/holon-review-executions.jsonl"


def _print_review_summary(
    target: str,
    max_iterations: int,
    loop_res: dict[str, Any],
    summary_lines: list[str],
    *,
    approval_status: str | None = None,
) -> None:
    consensus = loop_res.get("consensus", {})
    ci = loop_res.get("ci_checks", {})
    print("\n================== Holon Review Loop Summary ==================")
    print(f"  Target         : {target}")
    print(f"  Iterations     : {consensus.get('iterations', 1)} / {loop_res.get('max_iterations', max_iterations)}")
    print(
        f"  CI Checks      : {ci.get('total', 0)} total, {ci.get('passed', 0)} passed, "
        f"{ci.get('failed', 0)} failed, {ci.get('pending', 0)} pending ({ci.get('source', 'unknown')})"
    )
    for line in summary_lines:
        print(line)
    print(f"  Consensus      : {consensus.get('status', 'unknown').upper()}")
    if approval_status is None and loop_res.get("error"):
        print(f"  Reason         : {_bounded_error_context(str(loop_res['error']))}")
    print("===============================================================\n")
    if approval_status == "awaiting_host_check":
        print(
            "Review Loop reached consensus in the container; "
            "the host still checks the acceptance criteria before posting the approval."
        )
        print()
    elif approval_status == "approved":
        print(
            "[REVIEW APPROVED] Review Loop reached consensus approval; "
            "do not merge before the independent acceptance check has passed (the flow never merges to main)."
        )
        print()
