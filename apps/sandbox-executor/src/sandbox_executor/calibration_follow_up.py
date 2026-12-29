from __future__ import annotations

import contextlib
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sandbox_executor.budgets import resolve_review_ci_wait_seconds
from sandbox_executor.calibration_follow_up_ledger import (
    FOLLOW_UP_SUFFIX,
    CarryOverError,
    GitRepo,
    calibration_report_between,
    commit_carry_over,
    follow_up_reusable,
    plan_carry_over,
    push_follow_up,
)
from sandbox_executor.flow.constants import CI_REGISTRATION_POLL_SECONDS
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import CI_CHECK_FIELDS, MERGEABILITY_FIELDS, GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.github.ci_wait import CI_WAIT_POLL_CEILING_SECONDS
from sandbox_executor.flow.github.mergeability_policy import gh_view_verdict
from sandbox_executor.flow.stage5 import Stage5Outcome, run_stage5
from sandbox_executor.flow.stage5_verdict import resolve_execution_verdict
from sandbox_executor.flow.stages.calibrate import stage5_steps
from sandbox_executor.plan_paths import bare_branch, calibration_report_for_branch
from sandbox_executor.redaction import redact_agent_secrets

CALIBRATED_SUFFIX = "/calibrated"
MERGED_PR_FIELDS = "number,state,mergeCommit,baseRefName"
MERGED_STATE = "MERGED"
MERGEABLE_STATE = "MERGEABLE"
CI_READ_TIMEOUT_SECONDS = 60.0
MERGED_HEAD_KEY = "merged_head"
FOLLOW_UP_PR_FIELDS = "number,state"
OPEN_STATE = "OPEN"
_REF_PREFIXES = ("refs/remotes/origin/", "origin/", "refs/heads/")


class FollowUpRefusal(RuntimeError):
    pass


@dataclass(frozen=True)
class FollowUpRequest:
    execution_branch: str
    target_worktree: str
    base: str = "main"
    dry_run: bool = False


@dataclass(frozen=True)
class MergedPr:
    number: int
    merge_sha: str
    base_ref: str


def run_standalone_stage5(execution_branch: str, target_worktree: str, merged_head: str) -> Stage5Outcome:
    context = FlowContext(
        target_worktree=target_worktree,
        execution_branch=execution_branch,
        dry_run=False,
        token_reduce=False,
        targeted_execute_tests=True,
        targeted_review_tests=True,
    )
    verdict = resolve_execution_verdict(target_worktree, execution_branch)
    # why: stdout carries only the follow-up summary, so everything Stage 5 prints goes to stderr
    with contextlib.redirect_stdout(sys.stderr):
        context.log(f"Stage 5 calibrates {execution_branch}, merged at {merged_head}.")
        outcome = run_stage5(context, stage5_steps(), verdict)
    outcome.report_dict[MERGED_HEAD_KEY] = merged_head
    return outcome


@dataclass
class FollowUpSeams:
    adapter: GitHubAdapter
    git: GitRepo
    run_stage5: Callable[[str, str, str], Stage5Outcome] = run_standalone_stage5
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    ci_wait_seconds: float = field(default_factory=lambda: resolve_review_ci_wait_seconds(os.environ))
    log: Callable[[str], None] = field(default=lambda message: print(message, file=sys.stderr))


def default_seams(target_worktree: str) -> FollowUpSeams:
    repo_dir = os.path.abspath(target_worktree)
    return FollowUpSeams(adapter=GitHubAdapter(repo_dir), git=GitRepo(repo_dir))


@dataclass(frozen=True)
class FollowUpGate:
    ci_status: dict[str, Any]
    mergeable: str

    @property
    def passed(self) -> bool:
        return bool(self.ci_status.get("all_passed")) and self.mergeable == MERGEABLE_STATE

    def check_names(self, bucket: str) -> list[str]:
        checks = self.ci_status.get("checks") or []
        return [str(check.get("name") or "?") for check in checks if str(check.get("bucket", "")).lower() == bucket]

    def describe(self) -> str:
        failed = ", ".join(self.check_names("fail")) or "none"
        pending = ", ".join(self.check_names("pending")) or "none"
        return f"failed checks: {failed}; pending checks: {pending}; mergeable: {self.mergeable}"


@dataclass
class FollowUpResult:
    follow_up_branch: str
    dry_run: bool = False
    exit_code: int = 1
    refusal: str | None = None
    merged_pr: MergedPr | None = None
    calibrated_branch: str = ""
    report_path: str = ""
    merged_head: str = ""
    rows_appended: dict[str, int] = field(default_factory=dict)
    follow_up_sha: str = ""
    nothing_to_land: bool = False
    pr_number: int | None = None
    pr_url: str = ""
    gate: FollowUpGate | None = None


def local_branch_name(branch: str) -> str:
    for prefix in _REF_PREFIXES:
        if branch.startswith(prefix):
            return branch[len(prefix) :]
    return branch


def follow_up_branch_name(execution_branch: str) -> str:
    return f"{bare_branch(execution_branch)}{FOLLOW_UP_SUFFIX}"


def follow_up_commit_message(pr_number: int) -> str:
    return f"chore(calibration): land calibration for merged PR #{pr_number}"


def _merged_pr_from(data: dict[str, Any], execution_branch: str) -> MergedPr:
    number, state = data.get("number"), str(data.get("state") or "").upper()
    if not isinstance(number, int):
        raise FollowUpRefusal(f"no pull request found for {execution_branch}")
    if state != MERGED_STATE:
        raise FollowUpRefusal(f"PR #{number} for {execution_branch} is {state or 'in an unknown state'}, not MERGED")
    merge_commit = data.get("mergeCommit")
    merge_sha = str(merge_commit.get("oid") or "") if isinstance(merge_commit, dict) else ""
    if not merge_sha:
        raise FollowUpRefusal(f"PR #{number} for {execution_branch} is MERGED but has no merge commit")
    return MergedPr(number, merge_sha, str(data.get("baseRefName") or ""))


def read_merged_pr(adapter: GitHubAdapter, execution_branch: str) -> MergedPr:
    view = adapter.gh(["pr", "view", local_branch_name(execution_branch), "--json", MERGED_PR_FIELDS])
    if view.returncode != 0:
        detail = redact_agent_secrets(str(view.stderr or view.stdout or "").strip())
        raise FollowUpRefusal(f"could not read the pull request of {execution_branch}: {detail or 'not found'}")
    data = parse_gh_json(view.stdout)
    if not isinstance(data, dict):
        raise FollowUpRefusal(f"gh pr view returned invalid JSON for {execution_branch}")
    return _merged_pr_from(data, execution_branch)


def _require_refs(seams: FollowUpSeams, request: FollowUpRequest, merged: MergedPr) -> None:
    git, execution = seams.git, local_branch_name(request.execution_branch)
    if git.call(["fetch", "origin"]).returncode != 0:
        raise FollowUpRefusal("git fetch origin failed")
    if not (git.resolves(f"refs/heads/{execution}") or git.resolves(f"refs/remotes/origin/{execution}")):
        raise FollowUpRefusal(
            f"execution branch {execution} exists neither locally nor on origin; "
            f"restore it with `git fetch origin pull/{merged.number}/head:{execution}`"
        )
    if not git.resolves(f"refs/remotes/origin/{request.base}"):
        raise FollowUpRefusal(f"base branch origin/{request.base} does not exist")
    if merged.base_ref and merged.base_ref != request.base:
        seams.log(f"Warning: PR #{merged.number} was merged into {merged.base_ref}, not {request.base}.")


def _follow_up_parent(git: GitRepo, base: str, follow_up: str) -> str:
    base_ref, remote_follow_up = f"refs/remotes/origin/{base}", f"refs/remotes/origin/{follow_up}"
    if not git.resolves(remote_follow_up):
        return base_ref
    if not follow_up_reusable(git, base_ref, remote_follow_up):
        raise FollowUpRefusal(f"{follow_up} already exists on origin with commits this command did not make")
    return remote_follow_up if git.lines(["rev-list", f"{base_ref}..{remote_follow_up}"]) else base_ref


def _run_stage5(seams: FollowUpSeams, request: FollowUpRequest, merged: MergedPr) -> Stage5Outcome:
    try:
        return seams.run_stage5(local_branch_name(request.execution_branch), request.target_worktree, merged.merge_sha)
    except (RuntimeError, OSError, ValueError) as error:
        raise FollowUpRefusal(f"Stage 5 failed: {redact_agent_secrets(str(error))}") from error


def _execution_ref(git: GitRepo, execution: str) -> str:
    local_ref = f"refs/heads/{execution}"
    return local_ref if git.resolves(local_ref) else f"refs/remotes/origin/{execution}"


def _record_calibration(git: GitRepo, request: FollowUpRequest, outcome: Stage5Outcome, result: FollowUpResult) -> None:
    report = outcome.report_dict
    execution = local_branch_name(request.execution_branch)
    result.merged_head = str(report.get(MERGED_HEAD_KEY) or "")
    result.calibrated_branch = str(report.get("calibrated_branch") or f"{bare_branch(execution)}{CALIBRATED_SUFFIX}")
    fallback = calibration_report_for_branch(str(report.get("plan_branch") or ""))
    calibrated_ref = f"refs/heads/{result.calibrated_branch}"
    result.report_path = calibration_report_between(git, _execution_ref(git, execution), calibrated_ref, fallback)
    if not result.report_path:
        raise FollowUpRefusal(f"no calibration report found on {result.calibrated_branch}")


def _follow_up_pr_body(request: FollowUpRequest, result: FollowUpResult, merged: MergedPr) -> str:
    return "\n".join(
        [
            f"Lands the calibration of PR #{merged.number}, which was merged before Stage 5 published it.",
            "",
            f"- Merged PR: #{merged.number}",
            f"- Merge commit: `{merged.merge_sha}`",
            f"- Execution branch: `{local_branch_name(request.execution_branch)}`",
            f"- Calibrated branch: `{result.calibrated_branch}`",
            f"- Calibration report: `{result.report_path}`",
        ]
    )


def _submit_follow_up_pr(
    adapter: GitHubAdapter, follow_up: str, base: str, title: str, body: str
) -> tuple[str, int | None, GhResult]:
    view = adapter.gh(["pr", "view", follow_up, "--json", FOLLOW_UP_PR_FIELDS])
    data = parse_gh_json(view.stdout) if view.returncode == 0 else None
    # why: gh pr view also finds a closed earlier follow-up PR, and editing that one would never land the calibration
    if not isinstance(data, dict) or str(data.get("state") or OPEN_STATE).upper() == OPEN_STATE:
        return adapter.open_or_update(follow_up, base, title, body, draft=False)
    created = adapter.gh(["pr", "create", "--base", base, "--head", follow_up, "--title", title, "--body", body])
    return "create", None, GhResult(True, created.returncode, created.stdout, created.stderr)


def _open_follow_up_pr(
    seams: FollowUpSeams, request: FollowUpRequest, result: FollowUpResult, merged: MergedPr
) -> None:
    title = f"chore(calibration): calibration for merged PR #{merged.number}"
    body = _follow_up_pr_body(request, result, merged)
    follow_up = result.follow_up_branch
    action, number, gh = _submit_follow_up_pr(seams.adapter, follow_up, request.base, title, body)
    if action == "error" or not gh.ok:
        raise FollowUpRefusal(f"could not open the follow-up PR for {follow_up}: {gh.output}")
    result.pr_url = next((line.strip() for line in gh.stdout.splitlines() if "/pull/" in line), "")
    url_number = result.pr_url.rsplit("/", 1)[-1]
    result.pr_number = number if number is not None or not url_number.isdigit() else int(url_number)


def _read_ci_status(adapter: GitHubAdapter, follow_up: str) -> dict[str, Any]:
    args = ["pr", "checks", follow_up, "--json", CI_CHECK_FIELDS]
    checks = parse_gh_json(adapter.gh_result(args, CI_READ_TIMEOUT_SECONDS).stdout)
    return summarise_ci_checks(checks if isinstance(checks, list) else [])


def _read_mergeability(adapter: GitHubAdapter, follow_up: str) -> tuple[str, bool]:
    view = adapter.gh_result(["pr", "view", follow_up, "--json", MERGEABILITY_FIELDS])
    data = parse_gh_json(view.stdout) if view.ok else None
    verdict, unknown = gh_view_verdict(data if isinstance(data, dict) else {})
    return str(verdict["mergeable"]), unknown


def _pause(seams: FollowUpSeams, deadline: float, interval: float) -> float:
    seams.sleep(max(0.0, min(interval, deadline - seams.clock())))
    return min(interval * 2, CI_WAIT_POLL_CEILING_SECONDS)


def wait_for_follow_up_gate(seams: FollowUpSeams, follow_up: str) -> FollowUpGate:
    deadline, interval = seams.clock() + seams.ci_wait_seconds, CI_REGISTRATION_POLL_SECONDS
    ci_status = _read_ci_status(seams.adapter, follow_up)
    while not (ci_status["failed"] or ci_status["all_passed"]) and seams.clock() < deadline:
        interval = _pause(seams, deadline, interval)
        ci_status = _read_ci_status(seams.adapter, follow_up)
    mergeable, unknown = _read_mergeability(seams.adapter, follow_up)
    while unknown and seams.clock() < deadline:
        interval = _pause(seams, deadline, interval)
        mergeable, unknown = _read_mergeability(seams.adapter, follow_up)
    return FollowUpGate(ci_status, mergeable)


def _publish(seams: FollowUpSeams, request: FollowUpRequest, result: FollowUpResult, merged: MergedPr) -> None:
    protected = (request.base, local_branch_name(request.execution_branch), result.calibrated_branch)
    push_follow_up(seams.git, result.follow_up_branch, protected)
    _open_follow_up_pr(seams, request, result, merged)
    result.gate = wait_for_follow_up_gate(seams, result.follow_up_branch)
    if not result.gate.passed:
        raise FollowUpRefusal(f"follow-up PR #{result.pr_number} is not ready: {result.gate.describe()}")
    result.exit_code = 0


def _land_follow_up(seams: FollowUpSeams, request: FollowUpRequest, result: FollowUpResult) -> None:
    merged = result.merged_pr = read_merged_pr(seams.adapter, request.execution_branch)
    seams.log(
        f"PR #{merged.number} was merged before calibration at {merged.merge_sha}; "
        "landing the calibration through a follow-up PR."
    )
    _require_refs(seams, request, merged)
    parent_ref = _follow_up_parent(seams.git, request.base, result.follow_up_branch)
    _record_calibration(seams.git, request, _run_stage5(seams, request, merged), result)
    carry_over = plan_carry_over(seams.git, parent_ref, f"refs/heads/{result.calibrated_branch}", result.report_path)
    result.rows_appended = carry_over.rows_appended
    if carry_over.is_empty and parent_ref == f"refs/remotes/origin/{request.base}":
        result.nothing_to_land, result.exit_code = True, 0
        return
    parent_sha = seams.git.output(["rev-parse", f"{parent_ref}^{{commit}}"])
    message = follow_up_commit_message(merged.number)
    result.follow_up_sha = commit_carry_over(seams.git, carry_over, parent_sha, message, result.follow_up_branch)
    if request.dry_run:
        result.exit_code = 0
        return
    _publish(seams, request, result, merged)


def calibrate_follow_up(request: FollowUpRequest, seams: FollowUpSeams) -> FollowUpResult:
    result = FollowUpResult(follow_up_branch=follow_up_branch_name(request.execution_branch), dry_run=request.dry_run)
    try:
        _land_follow_up(seams, request, result)
    except (FollowUpRefusal, CarryOverError) as refusal:
        result.refusal, result.exit_code = str(refusal), 1
    return result
