from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.stages import empty_diff_outcome, execute_outcome, touch_set_guard
from sandbox_executor.flow.stages.execute_outcome import _ExecuteOutcomeMixin
from sandbox_executor.flow.stages.intent_outcome_guard import (
    MISSING_STATED_OUTCOME,
    intent_outcome_failure,
    missing_stated_outcomes,
    outcome_present,
    requested_outcomes,
)

PLAN_BRANCH = "I-1-outcome/P-2-outcome/_"
EXEC_BRANCH = "I-1-outcome/P-2-outcome/E-3-outcome/_"
EXEC_ID = "E-3-outcome"
NOTES_REF = f"refs/remotes/origin/{EXEC_BRANCH}:executions/{EXEC_ID}.md"
START_TIME = "2026-12-20T00:00:00Z"


def _flow_context(tmp_path: Path, goal: str) -> FlowContext:
    return FlowContext(
        target_worktree=str(tmp_path),
        intent_data={"slug": "stated-outcome", "goal": goal},
        intent_branch="I-1-outcome/_",
        plan_branch=PLAN_BRANCH,
        execution_branch=EXEC_BRANCH,
    )


def _base_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "execution_id": EXEC_ID,
        "execution_branch": EXEC_BRANCH,
        "status": "success",
        "exit_code": 0,
    }
    payload.update(overrides)
    return payload


def _summary_row(
    summary: str = "Implemented fix.",
    pr_description: str | None = None,
    status: str | None = "success",
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "execution_id": EXEC_ID,
        "execution_branch": EXEC_BRANCH,
        "status": status,
        "summary": summary,
        "ledger_revision": 1,
    }
    if pr_description is not None:
        row["pr_description"] = pr_description
    return row


@dataclass
class _StubState:
    start_time: str
    repo_dir: str
    exec_branch: str
    exec_ref: str
    summary_row: dict[str, Any] | None
    base_payload: dict[str, Any]
    changed: list[str]


class _OutcomeHostStub(_ExecuteOutcomeMixin):
    def __init__(self, context: FlowContext, state: _StubState) -> None:
        self.context = context
        self._state = state

    @property
    def state(self) -> Any:
        return self._state

    def _fail(self, error: str, **payload: Any) -> StageResult:
        return StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.FAILED,
            start_time=self._state.start_time,
            end_time=self._state.start_time,
            payload=payload,
            error=error,
        )

    def _decomposed_outcome(self) -> StageResult:
        raise AssertionError("not expected in outcome guard test")


@pytest.fixture
def patch_git_and_ledger(monkeypatch: pytest.MonkeyPatch) -> Any:
    def _install(markdown: str | None) -> tuple[list[list[str]], list[tuple[str, dict[str, Any]]]]:
        git_calls: list[list[str]] = []
        appended_rows: list[tuple[str, dict[str, Any]]] = []

        def fake_run_git(args: list[str], cwd: str | None = None, check: bool = False, **_kwargs: Any) -> Any:
            git_calls.append(list(args))
            if markdown is None:
                return subprocess.CompletedProcess(args, 1, "", "missing")
            return subprocess.CompletedProcess(args, 0, markdown, "")

        def fake_append(_context: FlowContext, branch: str, row: dict[str, Any]) -> str | None:
            appended_rows.append((branch, row))
            return None

        monkeypatch.setattr(empty_diff_outcome, "run_git", fake_run_git)
        monkeypatch.setattr(touch_set_guard, "_append_superseding_execution_row", fake_append)
        return git_calls, appended_rows

    return _install


def test_normal_goal_returns_none_and_skips_git(tmp_path: Path, patch_git_and_ledger: Any) -> None:
    git_calls, appended_rows = patch_git_and_ledger("# Execution Record\nDone.\n")
    context = _flow_context(tmp_path, "Refactor helper module for clarity.")

    result = intent_outcome_failure(
        context, START_TIME, EXEC_BRANCH, _summary_row("Refactored helper."), _base_payload()
    )

    assert result is None
    assert git_calls == []
    assert appended_rows == []


@pytest.mark.parametrize(
    "goal",
    [
        "Fix the crash; this is not a confirmed cause investigation.",
        "Improve logging without a reproducing seed.",
        "Clean up tests with no root cause analysis required.",
        "Never require a reproducing seed for docs changes.",
        "Ignore confirmed cause when formatting files.",
    ],
)
def test_negated_mentions_return_empty_tuple(goal: str) -> None:
    assert requested_outcomes(goal) == ()


@pytest.mark.parametrize(
    ("goal", "record", "pr_description"),
    [
        (
            "Investigate flakiness and report a confirmed cause.",
            "# Execution Record\n\nConfirmed cause: stale lock file left after timeout.\n",
            "Confirmed cause: stale lock file left after timeout.",
        ),
        (
            "Identify the root cause of the worker stall.",
            "# Execution Record\n\n## Root Cause\n\nThe queue consumer blocked on a closed pipe.\n",
            "**Root cause:** The queue consumer blocked on a closed pipe.",
        ),
        (
            "Find the confirmed cause of the retry loop.",
            "# Execution Record\n\nThe confirmed cause was an unreset backoff counter.\n",
            "The root cause is an unreset backoff counter.",
        ),
    ],
)
def test_confirmed_cause_passes_when_both_surfaces_state_concrete_cause(
    tmp_path: Path,
    patch_git_and_ledger: Any,
    goal: str,
    record: str,
    pr_description: str,
) -> None:
    git_calls, appended_rows = patch_git_and_ledger(record)
    context = _flow_context(tmp_path, goal)

    result = intent_outcome_failure(
        context, START_TIME, EXEC_BRANCH, _summary_row(summary=pr_description), _base_payload()
    )

    assert result is None
    assert git_calls == [["show", NOTES_REF]]
    assert appended_rows == []


@pytest.mark.parametrize("record", [None, "", "   \n", "# Execution Record\n\nFixed the bug.\n"])
def test_missing_from_execution_record_fails_and_records_superseding_row(
    tmp_path: Path, patch_git_and_ledger: Any, record: str | None
) -> None:
    git_calls, appended_rows = patch_git_and_ledger(record)
    context = _flow_context(tmp_path, "Find and document the confirmed cause of the failure.")
    summary_row = _summary_row("Confirmed cause: stale cache entry persisted across retries.")

    result = intent_outcome_failure(context, START_TIME, EXEC_BRANCH, summary_row, _base_payload())

    assert result is not None
    assert git_calls == [["show", NOTES_REF]]
    assert result.stage is FlowStage.EXECUTE
    assert result.status is StageStatus.FAILED
    assert result.payload["failure_reason"] == MISSING_STATED_OUTCOME
    assert result.payload["retry_executor"] is True
    assert result.payload["missing_stated_outcomes"] == {"confirmed cause": ["execution record"]}
    assert result.payload["superseding_row_recorded"] is True
    assert result.error is not None
    assert "confirmed cause" in result.error
    assert "execution record" in result.error
    assert "executor" in result.error and "before review starts" in result.error
    assert len(appended_rows) == 1
    branch, superseding = appended_rows[0]
    assert branch == EXEC_BRANCH
    assert superseding["status"] == "failed"
    assert superseding["failure_reason"] == MISSING_STATED_OUTCOME


def test_missing_from_pr_description_fails_naming_seed_and_pr_surface(
    tmp_path: Path, patch_git_and_ledger: Any
) -> None:
    record = "# Execution Record\n\nReproducing seed: 424242\n"
    git_calls, appended_rows = patch_git_and_ledger(record)
    context = _flow_context(tmp_path, "Capture a reproducing seed for the fuzzer failure.")
    summary_row = _summary_row("Fixed the fuzzer failure.")

    result = intent_outcome_failure(context, START_TIME, EXEC_BRANCH, summary_row, _base_payload())

    assert result is not None
    assert git_calls == [["show", NOTES_REF]]
    assert len(appended_rows) == 1
    assert result.status is StageStatus.FAILED
    assert result.payload["failure_reason"] == MISSING_STATED_OUTCOME
    assert result.payload["retry_executor"] is True
    assert result.payload["missing_stated_outcomes"] == {"reproducing seed": ["PR description"]}
    assert result.error is not None
    assert "reproducing seed" in result.error
    assert "PR description" in result.error


def test_both_requested_with_only_one_satisfied_names_only_missing_outcome(
    tmp_path: Path, patch_git_and_ledger: Any
) -> None:
    record = "# Execution Record\n\nConfirmed cause: integer overflow in index.\n"
    patch_git_and_ledger(record)
    context = _flow_context(tmp_path, "Report both the confirmed cause and a reproducing seed.")
    summary_row = _summary_row("Confirmed cause: integer overflow in index.")

    result = intent_outcome_failure(context, START_TIME, EXEC_BRANCH, summary_row, _base_payload())

    assert result is not None
    assert result.payload["missing_stated_outcomes"] == {"reproducing seed": ["PR description", "execution record"]}
    assert result.error is not None
    assert "reproducing seed" in result.error
    assert "confirmed cause" not in result.error


@pytest.mark.parametrize(
    "text",
    [
        "Confirmed cause: TBD",
        "Confirmed cause: TODO",
        "Confirmed cause: N/A",
        "Confirmed cause: none",
        "Confirmed cause: unknown",
        "Confirmed cause: -",
        "Confirmed cause: ?",
        "Confirmed cause:",
        "**Confirmed cause:** **TBD**",
        "Confirmed cause: `N/A`.",
        "## Confirmed Cause\n\nTBD\n",
        "| Confirmed cause | none |",
    ],
)
def test_placeholder_values_are_rejected(text: str) -> None:
    assert outcome_present(text, "confirmed cause") is False


def test_pr_description_takes_precedence_over_summary(tmp_path: Path, patch_git_and_ledger: Any) -> None:
    record = "# Execution Record\n\nConfirmed cause: race in shutdown hook.\n"
    patch_git_and_ledger(record)
    goal = "State the confirmed cause of the shutdown failure."
    context = _flow_context(tmp_path, goal)

    passing_row = _summary_row(
        summary="Fixed shutdown failure.",
        pr_description="Confirmed cause: race in shutdown hook.",
    )
    assert intent_outcome_failure(context, START_TIME, EXEC_BRANCH, passing_row, _base_payload()) is None

    failing_row = _summary_row(
        summary="Confirmed cause: race in shutdown hook.",
        pr_description="Fixed shutdown failure without mentioning cause.",
    )
    failed = intent_outcome_failure(context, START_TIME, EXEC_BRANCH, failing_row, _base_payload())
    assert failed is not None
    assert failed.payload["missing_stated_outcomes"] == {"confirmed cause": ["PR description"]}


def test_guard_empty_diff_invokes_intent_outcome_guard_after_non_empty_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patch_git_and_ledger: Any
) -> None:
    git_calls, appended_rows = patch_git_and_ledger("# Execution Record\n\nFixed crash.\n")
    monkeypatch.setattr(execute_outcome, "_resolve_branch_ref", lambda _repo, _branch: "refs/remotes/origin/plan")
    monkeypatch.setattr(execute_outcome, "changed_paths", lambda _repo, _plan, _exec: ["src/app.py"])
    context = _flow_context(tmp_path, "Document the confirmed cause of the crash.")
    state = _StubState(
        start_time=START_TIME,
        repo_dir=str(tmp_path),
        exec_branch=EXEC_BRANCH,
        exec_ref=f"refs/remotes/origin/{EXEC_BRANCH}",
        summary_row=_summary_row("Fixed crash."),
        base_payload=_base_payload(),
        changed=[],
    )
    host = _OutcomeHostStub(context, state)

    result = host.guard_empty_diff()

    assert result is not None
    assert state.changed == ["src/app.py"]
    assert result.status is StageStatus.FAILED
    assert result.payload["failure_reason"] == MISSING_STATED_OUTCOME
    assert result.payload["retry_executor"] is True
    assert git_calls == [["show", NOTES_REF]]
    assert len(appended_rows) == 1


def test_guard_empty_diff_routes_empty_diff_without_calling_outcome_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome_called = False

    def fail_if_called(*_args: Any, **_kwargs: Any) -> StageResult | None:
        nonlocal outcome_called
        outcome_called = True
        return None

    empty_result = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.FAILED,
        start_time=START_TIME,
        end_time=START_TIME,
        payload={"failure_reason": "empty_diff"},
        error="empty diff",
    )
    monkeypatch.setattr(execute_outcome, "_resolve_branch_ref", lambda _repo, _branch: "refs/remotes/origin/plan")
    monkeypatch.setattr(execute_outcome, "changed_paths", lambda _repo, _plan, _exec: [])
    monkeypatch.setattr(execute_outcome, "empty_diff_failure", lambda *_args: empty_result)
    monkeypatch.setattr(execute_outcome, "intent_outcome_failure", fail_if_called)
    context = _flow_context(tmp_path, "Document the confirmed cause of the crash.")
    state = _StubState(
        start_time=START_TIME,
        repo_dir=str(tmp_path),
        exec_branch=EXEC_BRANCH,
        exec_ref=f"refs/remotes/origin/{EXEC_BRANCH}",
        summary_row=_summary_row("No changes."),
        base_payload=_base_payload(),
        changed=[],
    )
    host = _OutcomeHostStub(context, state)

    result = host.guard_empty_diff()

    assert result is empty_result
    assert outcome_called is False


def test_missing_stated_outcomes_returns_sorted_surfaces() -> None:
    missing = missing_stated_outcomes(
        "Report the confirmed cause and reproducing seed.",
        None,
        "Confirmed cause: TBD",
    )
    assert missing == {
        "confirmed cause": ["PR description", "execution record"],
        "reproducing seed": ["PR description", "execution record"],
    }


@pytest.mark.parametrize(
    ("text", "outcome"),
    [
        ("Identify the root cause of the worker stall.", "confirmed cause"),
        ("Find and document the confirmed cause of the failure.", "confirmed cause"),
        ("Capture a reproducing seed for the fuzzer failure.", "reproducing seed"),
        ("No confirmed cause: still investigating.", "confirmed cause"),
        ("Did not find a root cause: logs were truncated.", "confirmed cause"),
        ("No root cause was identified during this run.", "confirmed cause"),
    ],
)
def test_echoed_goal_prose_and_negated_inline_mentions_are_rejected(text: str, outcome: str) -> None:
    assert outcome_present(text, outcome) is False


@pytest.mark.parametrize(
    "text",
    [
        "## Confirmed Cause\n\nConfirmed cause: TBD\n",
        "## Confirmed Cause\n\nConfirmed cause:\n",
        "## Confirmed Cause\n\n| Confirmed cause | none |\n",
        "## Confirmed Cause\n\n| Field | Value |\n| --- | --- |\n| Confirmed cause | TBD |\n",
    ],
)
def test_heading_with_repeated_blank_or_placeholder_label_is_rejected(text: str) -> None:
    assert outcome_present(text, "confirmed cause") is False


@pytest.mark.parametrize(
    "text",
    [
        "## Confirmed Cause\n\nConfirmed cause: stale lock file.\n",
        "## Confirmed Cause\n\n| Confirmed cause | stale lock file |\n",
    ],
)
def test_heading_with_substantive_repeated_label_or_table_row_passes(text: str) -> None:
    assert outcome_present(text, "confirmed cause") is True


@pytest.mark.parametrize("status", ["failed", "partial", None])
def test_non_success_status_skips_outcome_guard(tmp_path: Path, patch_git_and_ledger: Any, status: str | None) -> None:
    git_calls, appended_rows = patch_git_and_ledger("# Execution Record\n\nIncomplete run.\n")
    context = _flow_context(tmp_path, "Document the confirmed cause of the crash.")
    summary_row = _summary_row("Container failed before diagnosing.", status=status)
    base_payload = _base_payload(status=status)

    result = intent_outcome_failure(context, START_TIME, EXEC_BRANCH, summary_row, base_payload)

    assert result is None
    assert git_calls == []
    assert appended_rows == []
