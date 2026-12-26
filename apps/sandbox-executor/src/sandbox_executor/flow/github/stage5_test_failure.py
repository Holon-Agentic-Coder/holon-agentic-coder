from __future__ import annotations

import os
import re
from typing import Any

from sandbox_executor.calibration.run import calibration_commit_env
from sandbox_executor.entrypoint import (
    review_failure_detail,
    targeted_test_mode,
    test_failure_classify,
    test_failure_record,
)
from sandbox_executor.failure_classification import UNDIAGNOSED_CLASSIFICATION
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.host_remote import DEFAULT_REMOTE, push_commit, remote_error
from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.redaction import redact_agent_secrets

LEDGER_RELPATH = test_failure_record.LEDGER_RELPATH
MAX_RECORDED_IDS = test_failure_record.MAX_RECORDED_IDS
STAGE_5 = test_failure_record.STAGE_5
TestFailureEvidence = test_failure_record.TestFailureEvidence
excerpts_by_test = test_failure_record.excerpts_by_test
record_test_failure = test_failure_record.record_test_failure
recorded_failures = test_failure_record.recorded_failures
_RERUN_COMMAND = test_failure_classify.RERUN_COMMAND
_UNIT_TEST_MARKER_SELECTION = targeted_test_mode.UNIT_TEST_MARKER_SELECTION
_select_targeted_tests = targeted_test_mode.select_targeted_tests
_run_targeted_selection = targeted_test_mode.run_targeted_selection
_failed_test_ids_from_output = review_failure_detail.failed_test_ids

UNKNOWN_EXECUTION_ID = "E-unknown"
_LOG_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\S*Z ?")
_GH_LOG_PREFIX_COLUMNS = 2
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_NESTED_PYTEST_PREFIX = re.compile(r"^E\s+(?=(?:\[gw\d+\]\s*)?(?:FAILED|ERROR)\s+\S)")


def _nested_failure_lines(text: str) -> str:
    unwrapped: list[str] = []
    for raw_line in text.splitlines():
        line = _ANSI.sub("", raw_line).strip()
        if _NESTED_PYTEST_PREFIX.match(line):
            unwrapped.append(_NESTED_PYTEST_PREFIX.sub("", line, count=1))
    return "\n".join(unwrapped)


def check_log_failures(output: str) -> tuple[tuple[str, ...], str]:
    text = "\n".join(
        _LOG_TIMESTAMP.sub("", line.split("\t", _GH_LOG_PREFIX_COLUMNS)[-1]) for line in output.splitlines()
    )
    ids, _excerpts = recorded_failures(text)
    nested = _nested_failure_lines(text)
    if not nested:
        return ids, text
    nested_ids, _nested_excerpts = recorded_failures(nested)
    combined = tuple(sorted({*ids, *nested_ids})[:MAX_RECORDED_IDS])
    return combined, text


def _commit_and_push_ledger(context: FlowContext, branch: str) -> str | None:
    repo_dir = context.target_worktree
    head = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, check=False)
    ledger_paths = ledger_commit_paths(repo_dir, LEDGER_RELPATH[-1])
    if head.returncode != 0 or head.stdout.strip() != branch or not ledger_paths:
        context.log(f"Stage 5 test-failure row left uncommitted: HEAD is not '{branch}' or no ledger path exists.")
        return None
    run_git(["add", *ledger_paths], cwd=repo_dir, check=False)
    message = "chore(calibration): record stage 5 test failure"
    commit = run_git(
        ["commit", "-m", message, "--", *ledger_paths], cwd=repo_dir, env=calibration_commit_env(), check=False
    )
    if commit.returncode != 0:
        context.log(f"Warning: committing the Stage 5 test-failure row failed: {redact_agent_secrets(commit.stderr)}")
        return None
    if context.skip_push:
        return None
    ledger_head = run_git(["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    if remote_error(push_commit, repo_dir, f"refs/heads/{branch}", branch, DEFAULT_REMOTE, context.log) is not None:
        return None
    return ledger_head


def record_stage5_test_failure(context: FlowContext, final_head: str, output: str) -> dict[str, Any] | None:
    ids, text = check_log_failures(output)
    if not ids:
        return None
    branch = context.execution_branch or context.intent_branch or ""
    execution_id = next((part for part in branch.split("/") if part.startswith("E-")), UNKNOWN_EXECUTION_ID)
    evidence = TestFailureEvidence(
        run_id=f"{execution_id}:{final_head}",
        stage=STAGE_5,
        head_sha=final_head,
        failing_ids=ids,
        excerpts=excerpts_by_test(text, ids),
        classification=UNDIAGNOSED_CLASSIFICATION,
    )
    ledger_path = os.path.join(context.target_worktree, *LEDGER_RELPATH)
    row = record_test_failure(ledger_path, evidence, branch=branch, execution_id=execution_id)
    if row is None or context.dry_run:
        return row
    try:
        head_after_push = _commit_and_push_ledger(context, branch)
    except Exception as exc:
        context.log(f"Warning: committing the Stage 5 test-failure row failed: {redact_agent_secrets(str(exc))}")
        head_after_push = None
    return {**row, "pushed": head_after_push is not None, "head_after_push": head_after_push}
