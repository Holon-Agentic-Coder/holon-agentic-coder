#!/usr/bin/env python3
import argparse
import os
import sys
from typing import Any

from sandbox_executor.agent_runner import get_workspace_dir
from sandbox_executor.entrypoint import review_loop
from sandbox_executor.entrypoint.review_loop_args import TARGETED_REVIEW_TESTS_FLAG
from sandbox_executor.entrypoint.review_loop_prompt import FindingDisposition, FindingRow

SAVED_FIX_FINDING_ID = "saved-resolver-fix"
SAVED_FIX_SEVERITY = "important"
SAVED_FIX_SUMMARY = "Fix which the stopped resolver of this flow saved as a patch"
UNREAD_CHANGES_ERROR = "Saved fix check refused: git status failed, so the changed paths are not known"
NO_CHANGED_PATH_ERROR = "Saved fix check refused: the worktree holds no changed path, so there is no fix to check"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="saved_fix_check",
        description="Check and commit the saved resolver fix which the host applied to the worktree; runs no agent.",
    )
    parser.add_argument("target", help="Target execution branch name, PR number, or PR URL.")
    parser.add_argument("pos_agent", nargs="?", default=None, help="Agent runner of the flow; no agent is started.")
    parser.add_argument("pos_model", nargs="?", default=None, help="Model of the flow; no agent is started.")
    parser.add_argument("--iteration", type=int, default=1, help="Label of the review pass in the commit message.")
    parser.add_argument("--findings-file", default=None, help="Path to the host's input JSON with the touch set.")
    parser.add_argument("--result-file", default=None, help="Path to write the resolver outcome JSON.")
    parser.add_argument("--target-worktree", default=None, help="Target worktree directory override.")
    parser.add_argument(
        TARGETED_REVIEW_TESTS_FLAG,
        action="store_true",
        default=False,
        help="Run only the tests that import the changed modules instead of the full test command.",
    )
    return parser


def _saved_fix_rows(changed_paths: list[str]) -> tuple[FindingRow, FindingDisposition]:
    path = changed_paths[0] if changed_paths else ""
    finding = FindingRow(SAVED_FIX_FINDING_ID, SAVED_FIX_SEVERITY, path, None, (), SAVED_FIX_SUMMARY, "")
    applied = FindingDisposition(
        SAVED_FIX_FINDING_ID, SAVED_FIX_SEVERITY, path, None, SAVED_FIX_SUMMARY, disposition="applied"
    )
    return finding, applied


def _check_saved_fix(args: argparse.Namespace, repo_dir: str, head_branch: str) -> dict[str, Any]:
    touch_set = review_loop._load_resolver_touch_set(args.findings_file or args.result_file)
    pre_check_head = ""
    error: str | None = None
    try:
        head_res = review_loop._checked(["git", "rev-parse", "HEAD"], repo_dir, "resolve")
        pre_check_head = (head_res.stdout or "").strip()
    except review_loop._prepare.ReviewPreparationError as exc:
        error = f"Saved fix HEAD read failed: {review_loop._bounded_error_context(str(exc))}"
    intent_data = review_loop._intent_row(repo_dir, head_branch)
    review_loop.with_module_budget_flag(os.environ, intent_data)
    read_paths = review_loop._worktree_changed_paths(repo_dir)
    changed_paths = read_paths or []
    if error is None and not changed_paths:
        error = UNREAD_CHANGES_ERROR if read_paths is None else NO_CHANGED_PATH_ERROR
    finding, applied = _saved_fix_rows(changed_paths)
    dispositions: tuple[FindingDisposition, ...] = (applied,)
    head_sha, lint_ok, tests_ok = pre_check_head, False, False
    try:
        with review_loop._RESOLVER_TESTS.scoped(args.targeted_review_tests, changed_paths):
            if error is None:
                options = review_loop.CommitOptions(
                    pre_resolver_head=pre_check_head, intent_data=intent_data, touch_set=touch_set
                )
                dispositions, head_sha, lint_ok, tests_ok, error = review_loop._commit_resolution(
                    repo_dir, head_branch, args.iteration, dispositions, options
                )
    except (OSError, RuntimeError, ValueError) as exc:
        # why: whatever escapes verification or commit, the host still gets a result with the error preserved
        error = f"Saved fix verification or commit failed: {review_loop._bounded_error_context(str(exc))}"
    result = review_loop._ResolverRunOutcome(
        dispositions,
        head_sha,
        lint_ok,
        tests_ok,
        error,
        "",
        test_fields=review_loop._RESOLVER_TESTS.outcome_fields(),
    )
    return review_loop._build_resolver_outcome(args, head_branch, repo_dir, [finding], result)


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.iteration < 1:
        parser.error(f"--iteration must be at least 1, got {args.iteration}.")
    repo_dir = args.target_worktree or get_workspace_dir()
    os.makedirs(repo_dir, exist_ok=True)
    try:
        review = review_loop._prepare._prepare_workspace(repo_dir, args.target, run_cmd_fn=review_loop.run_cmd)
    except review_loop._prepare.ReviewPreparationError as exc:
        review_loop._prepare._fail_preparation(repo_dir, args.target, exc, False, result_file=args.result_file)
        return
    outcome = _check_saved_fix(args, repo_dir, review.head_branch)
    review_loop._write_json_result_file(args.result_file, outcome)
    sys.exit(outcome["exit_code"])


if __name__ == "__main__":
    main()
