from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sandbox_executor.calibration import parse_evaluated_commit_sha, read_git_file
from sandbox_executor.flow.calibrate_staleness import HeadMoveCheck, head_move_since_calibration
from sandbox_executor.flow.github.ci_failure_detail import short_sha
from sandbox_executor.plan_paths import CALIBRATION_REPORT_SUFFIX, PLANS_DIR, split_plan_branch

CALIBRATION_REPORT_STALE = "calibration_report_stale"

CarriedReportReader = Callable[[str, str, str], str | None]
HeadMoveRule = Callable[[str, str, str, str | None], HeadMoveCheck]
HeadMoveSinceEvaluation = Callable[[str, str], HeadMoveCheck]


@dataclass(frozen=True)
class GatedPullRequest:
    repo_dir: str
    head_sha: str
    base_branch: str
    execution_branch: str
    diff_paths: tuple[str, ...]


def read_carried_report_at_head(repo_dir: str, head_sha: str, report_path: str) -> str | None:
    report_text = read_git_file(head_sha, report_path, target_worktree=repo_dir)
    return report_text


def _recorded_evaluated_sha(report_text: str) -> str | None:
    # why: the parser opens a single-line text that does not start with a dash as a file path
    if "\n" not in report_text and not report_text.startswith("-"):
        return None
    return parse_evaluated_commit_sha(report_text)


def carried_report_refusal_cause(
    report_text: str | None, head_sha: str, head_move: HeadMoveSinceEvaluation
) -> str | None:
    if not head_sha:
        return "the pull request head is unknown, so the carried calibration report cannot be checked (fail closed)"
    head = short_sha(head_sha)
    if not report_text or not report_text.strip():
        return f"the carried calibration report could not be read at head {head} (fail closed)"
    evaluated_sha = _recorded_evaluated_sha(report_text)
    if not evaluated_sha:
        return f"the carried calibration report at head {head} records no evaluated commit SHA (fail closed)"
    check = head_move(evaluated_sha, head_sha)
    if not check.moved:
        return None
    single_line_reason = " ".join(check.reason.split())
    return (
        f"the carried calibration report evaluated {short_sha(evaluated_sha)} but the pull request head is {head} "
        f"({single_line_reason}); re-run calibration"
    )


def is_carried_report(path: str) -> bool:
    in_plans = path.startswith(f"{PLANS_DIR}/")
    return in_plans and path.endswith(CALIBRATION_REPORT_SUFFIX)


def carried_reports_to_judge(diff_paths: Sequence[str], execution_branch: str) -> tuple[str, ...]:
    carried = tuple(path for path in diff_paths if is_carried_report(path))
    _, plan_id = split_plan_branch(execution_branch)
    own_report_name = f"{plan_id}{CALIBRATION_REPORT_SUFFIX}"
    own = tuple(path for path in carried if plan_id and path.rsplit("/", 1)[-1] == own_report_name)
    # why: a combined pull request carries child reports that record child heads, never the parent head
    return own or carried


def stale_carried_report_cause(
    pull_request: GatedPullRequest,
    read_report: CarriedReportReader | None = None,
    head_move_rule: HeadMoveRule | None = None,
) -> str | None:
    # why: resolved at call time, so a test that replaces the module's reader reaches the gate's default
    read = read_report or read_carried_report_at_head
    rule = head_move_rule or head_move_since_calibration

    for report_path in carried_reports_to_judge(pull_request.diff_paths, pull_request.execution_branch):
        report_text = read(pull_request.repo_dir, pull_request.head_sha, report_path)
        if cause := carried_report_refusal_cause(
            report_text,
            pull_request.head_sha,
            lambda evaluated_sha, head_sha: rule(
                pull_request.repo_dir, evaluated_sha, head_sha, pull_request.base_branch or None
            ),
        ):
            return f"{report_path}: {cause}"
    return None
