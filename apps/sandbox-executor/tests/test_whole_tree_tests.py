from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import (
    executor_targeted_run,
    review_loop_verify,
    whole_tree_tests,
)
from sandbox_executor.entrypoint.executor_targeted_run import (
    TargetedSelectionInputs,
    measure_targeted_executor_tests,
)
from sandbox_executor.entrypoint.executor_test_run import FixRunner
from sandbox_executor.entrypoint.rejected_attempt import load_rejected_attempt
from sandbox_executor.entrypoint.review_loop_commit import _RESOLVER_PATHSPEC
from sandbox_executor.entrypoint.review_loop_resolver import _ResolverTurnAttempt
from sandbox_executor.entrypoint.review_loop_test_repair import MAX_TEST_REPAIR_TURNS, TestRepair
from sandbox_executor.entrypoint.review_loop_verify import VerifyCallbacks, _verify_targeted_tests, _verify_tests
from sandbox_executor.entrypoint.review_markdown_gate import MarkdownGateOutcome
from sandbox_executor.entrypoint.targeted_test_mode import (
    NO_TARGETED_TESTS_REASON,
    NOT_MEASURED,
    ReviewTestRun,
)
from sandbox_executor.entrypoint.test_failure_classify import BaseSnapshot, RerunResult, ShortSummaryRunner
from sandbox_executor.entrypoint.test_failure_loop import FixRequest, LoopPorts, TestFailureLoop
from sandbox_executor.entrypoint.test_failure_record import STAGE_3
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.entrypoint.whole_tree_tests import (
    STATUS_ABSENT,
    STATUS_CLEARED_PRE_EXISTING,
    STATUS_FAILED,
    STATUS_PASSED,
    WholeTreeRunOptions,
    format_whole_tree_failure,
    load_whole_tree_tests,
    run_whole_tree_tests,
    whole_tree_test_command,
)
from sandbox_executor.flow.review import consolidated_verification, local_tests, streaming_landing
from sandbox_executor.flow.review.consolidated_verification import _verify_targeted_tree
from sandbox_executor.flow.review.streaming_landing import _CombinedTreeVerifier
from sandbox_executor.last_test_run import FailedTests, forget_test_runs, last_failed_tests

from tests.process_helpers import ProcessResult, checked_git

LISTED_TEST_FILE = "tests/test_whole_tree_check.py"
LISTED_TEST_ID = f"{LISTED_TEST_FILE}::test_tree_invariant"
AFFECTED_TEST_FILE = "tests/test_affected.py"
AFFECTED_TEST_ID = f"{AFFECTED_TEST_FILE}::test_unit"
FAIL_MSG = "AssertionError: tree invariant broken by module change"
AFFECTED_FAIL_MSG = "AssertionError: affected regression"


def _failing_output(test_id: str = LISTED_TEST_ID, message: str = FAIL_MSG) -> str:
    return (
        f"=================================== FAILURES ===================================\n"
        f"__________________________________ test_fail ___________________________________\n"
        f"E       {message}\n"
        f"=========================== short test summary info ============================\n"
        f"FAILED {test_id} - {message}\n"
        f"1 failed in 0.20s\n"
    )


def _passing_output() -> str:
    return "1 passed in 0.10s\n"


@pytest.fixture(autouse=True)
def _clean_suite_run_record() -> Iterator[None]:
    forget_test_runs()
    yield
    forget_test_runs()


def _init_repo(tmp_path: Path, *, with_registry: bool = True, registry_text: str | None = None) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / LISTED_TEST_FILE).write_text("def test_tree_invariant():\n    assert True\n", encoding="utf-8")
    (repo / AFFECTED_TEST_FILE).write_text("def test_unit():\n    assert True\n", encoding="utf-8")
    if with_registry:
        reg = repo / "holon-config" / "hygiene" / "whole_tree_tests.json"
        reg.parent.mkdir(parents=True, exist_ok=True)
        content = registry_text if registry_text is not None else json.dumps({"tests": [LISTED_TEST_FILE]})
        reg.write_text(content, encoding="utf-8")
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "init")
    return repo


CLEAN_GIT_REPO = SimpleNamespace(run=lambda *_a, **_kw: ProcessResult(stdout="feature\n"))


def test_command_uses_parallel_workers_and_unit_markers_without_full_suite() -> None:
    cmd = whole_tree_test_command([LISTED_TEST_FILE])
    assert cmd[:3] == ("uv", "run", "pytest")
    assert "-n" in cmd and "auto" in cmd
    assert "--dist" in cmd and "worksteal" in cmd
    assert "-m" in cmd and "not integration_test and not stress" in cmd
    assert cmd[-1] == LISTED_TEST_FILE
    assert cmd[2:4] != ("task", "test")


@pytest.mark.parametrize(
    ("registry_text", "expected_fragment"),
    [
        ("{not-json", "could not read"),
        (json.dumps({"tests": ["tests/does_not_exist.py"]}), "missing test file"),
        (json.dumps({"tests": []}), "non-empty"),
        (json.dumps({"tests": [LISTED_TEST_FILE, LISTED_TEST_FILE]}), "duplicate"),
    ],
)
def test_unreadable_or_invalid_registry_fails_with_reason_never_empty(
    tmp_path: Path, registry_text: str, expected_fragment: str
) -> None:
    repo = _init_repo(tmp_path, with_registry=True, registry_text=registry_text)
    files, error = load_whole_tree_tests(str(repo))
    assert files is None and error is not None and expected_fragment in error

    logs: list[str] = []
    result = run_whole_tree_tests(str(repo), options=WholeTreeRunOptions(log_fn=logs.append))
    assert result.status == STATUS_FAILED and result.blocks_push
    assert expected_fragment in (result.error_reason or "")
    assert expected_fragment in format_whole_tree_failure(result)


def test_missing_registry_returns_absent_and_never_runs_pytest(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, with_registry=False)
    started: list[list[str]] = []
    result = run_whole_tree_tests(
        str(repo),
        options=WholeTreeRunOptions(
            runner=lambda argv, _c, _t: started.append(argv) or subprocess.CompletedProcess(argv, 0, "", "")
        ),
    )
    assert result.status == STATUS_ABSENT and not result.blocks_push
    assert started == []


def test_red_listed_run_records_failed_test_names_and_logs_count_and_seconds(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    logs: list[str] = []
    result = run_whole_tree_tests(
        str(repo),
        options=WholeTreeRunOptions(
            runner=lambda argv, _c, _t: subprocess.CompletedProcess(argv, 1, _failing_output(), ""),
            base_rerun=lambda _ids: RerunResult(True, (), True, _passing_output(), 0, 0.1, str(repo)),
            log_fn=logs.append,
        ),
    )
    assert result.status == STATUS_FAILED and result.blocks_push
    assert result.failing_ids == (LISTED_TEST_ID,)
    assert last_failed_tests() == FailedTests((LISTED_TEST_ID,))
    assert any("Whole-tree tests: 1 file(s) in " in line and "s" in line for line in logs)


@pytest.mark.parametrize(
    ("base_result_fn", "expected_status", "expect_blocks"),
    [
        (
            lambda root: RerunResult(False, (LISTED_TEST_ID,), True, _failing_output(), 1, 0.1, root),
            STATUS_CLEARED_PRE_EXISTING,
            False,
        ),
        (
            lambda root: RerunResult(True, (), True, _passing_output(), 0, 0.1, root),
            STATUS_FAILED,
            True,
        ),
        (
            lambda root: RerunResult(False, (), False, "", None, 0.0, root),
            STATUS_FAILED,
            True,
        ),
    ],
    ids=["same_failure_on_main", "passes_on_main", "unmeasurable_on_main"],
)
def test_main_comparison_clears_only_identical_pre_existing_failures(
    tmp_path: Path, base_result_fn, expected_status: str, expect_blocks: bool
) -> None:
    repo = _init_repo(tmp_path)
    logs: list[str] = []
    result = run_whole_tree_tests(
        str(repo),
        options=WholeTreeRunOptions(
            runner=lambda argv, _c, _t: subprocess.CompletedProcess(argv, 1, _failing_output(), ""),
            base_rerun=lambda _ids: base_result_fn(str(repo)),
            log_fn=logs.append,
        ),
    )
    assert result.status == expected_status
    assert result.blocks_push is expect_blocks
    if not expect_blocks:
        assert any(LISTED_TEST_ID in line for line in logs)


def test_register_untracked_registers_new_files_for_git_ls_files(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    new_file = repo / "src" / "untracked_bad.py"
    new_file.write_text("BAD = True\n", encoding="utf-8")

    def _runner(argv: list[str], cwd: str, _t: float) -> subprocess.CompletedProcess[str]:
        tracked = checked_git(Path(cwd), "ls-files").splitlines()
        if "src/untracked_bad.py" in tracked:
            return subprocess.CompletedProcess(argv, 1, _failing_output(), "")
        return subprocess.CompletedProcess(argv, 0, _passing_output(), "")

    result = run_whole_tree_tests(
        str(repo),
        register_untracked=True,
        options=WholeTreeRunOptions(
            runner=_runner,
            base_rerun=lambda _ids: RerunResult(True, (), True, _passing_output(), 0, 0.1, str(repo)),
        ),
    )
    assert result.status == STATUS_FAILED and result.blocks_push


def test_execute_stage_fails_on_red_listed_test_and_preserves_empty_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    started: list[tuple[str, ...]] = []

    def _fake_targeted(repo_dir: str, selection: list[str], _runner: Any) -> TestMeasurement:
        started.append(tuple(selection))
        if not selection:
            return NOT_MEASURED
        return TestMeasurement(1.0, 1, 0, 0, 0, None, _passing_output(), mode="targeted", seconds=0.1)

    monkeypatch.setattr(executor_targeted_run, "run_targeted_selection", _fake_targeted)
    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: [AFFECTED_TEST_FILE])
    monkeypatch.setattr(
        executor_targeted_run,
        "run_whole_tree_tests",
        lambda *_a, **_kw: whole_tree_tests.WholeTreeTestResult(
            status=STATUS_FAILED,
            measurement=TestMeasurement(0.0, 0, 1, 0, 1, None, _failing_output(), mode="targeted", seconds=0.2),
            output=_failing_output(),
            failing_ids=(LISTED_TEST_ID,),
            excerpts={LISTED_TEST_ID: FAIL_MSG},
            file_count=1,
            seconds=0.2,
        ),
    )
    monkeypatch.setattr(executor_targeted_run, "_run_failure_loop", lambda *_a, **_kw: None)

    fields = measure_targeted_executor_tests(str(repo), CLEAN_GIT_REPO, "success", inputs=TargetedSelectionInputs())
    assert fields["test_exit_code"] == 1
    assert fields["test_pass_rate"] == 0.0

    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: [])
    monkeypatch.setattr(
        executor_targeted_run,
        "run_whole_tree_tests",
        lambda *_a, **_kw: whole_tree_tests.WholeTreeTestResult(
            status=STATUS_PASSED,
            measurement=TestMeasurement(1.0, 1, 0, 0, 0, None, _passing_output(), mode="targeted", seconds=0.2),
            output=_passing_output(),
            file_count=1,
            seconds=0.2,
        ),
    )
    empty_fields = measure_targeted_executor_tests(
        str(repo), CLEAN_GIT_REPO, "success", inputs=TargetedSelectionInputs()
    )
    assert empty_fields["test_pass_rate"] is None
    assert empty_fields["test_run_error"] == NO_TARGETED_TESTS_REASON


def test_execute_stage_repair_turn_gets_name_and_message_and_reruns_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    state = {"fixed_listed": False, "broke_affected": False}
    prompts_seen: list[FixRequest] = []

    def _fake_targeted(_repo_dir: str, selection: list[str], _runner: Any) -> TestMeasurement:
        if state["broke_affected"]:
            return TestMeasurement(
                0.0,
                0,
                1,
                0,
                1,
                None,
                _failing_output(AFFECTED_TEST_ID, AFFECTED_FAIL_MSG),
                mode="targeted",
                seconds=0.1,
            )
        return TestMeasurement(1.0, 1, 0, 0, 0, None, _passing_output(), mode="targeted", seconds=0.1)

    def _fake_whole(*_a: Any, **_kw: Any) -> whole_tree_tests.WholeTreeTestResult:
        if state["fixed_listed"]:
            return whole_tree_tests.WholeTreeTestResult(
                status=STATUS_PASSED,
                measurement=TestMeasurement(1.0, 1, 0, 0, 0, None, _passing_output(), mode="targeted", seconds=0.1),
                output=_passing_output(),
                file_count=1,
                seconds=0.1,
            )
        return whole_tree_tests.WholeTreeTestResult(
            status=STATUS_FAILED,
            measurement=TestMeasurement(0.0, 0, 1, 0, 1, None, _failing_output(), mode="targeted", seconds=0.2),
            output=_failing_output(),
            failing_ids=(LISTED_TEST_ID,),
            excerpts={LISTED_TEST_ID: FAIL_MSG},
            file_count=1,
            seconds=0.2,
        )

    def _fake_loop(
        _workspace: str, _repo: Any, *, fixer: Any, first_run_seconds: float, run_selection: Any
    ) -> TestFailureLoop:
        def _fix(request: FixRequest) -> None:
            prompts_seen.append(request)
            state["fixed_listed"] = True
            state["broke_affected"] = True

        ports = LoopPorts(
            run_selection=run_selection,
            rerun_ids=lambda ids, _env: RerunResult(False, ids, True, _failing_output(), 1, 0.1, str(repo)),
            base_rerun=lambda _ids: RerunResult(True, (), True, _passing_output(), 0, 0.1, str(repo)),
            record=lambda _ev: {"action_id": "ACT-1"},
            stage=STAGE_3,
            fix_turn=_fix,
            ladder=("tier-1",),
            start_tier="tier-1",
        )
        return TestFailureLoop(ports)

    monkeypatch.setattr(executor_targeted_run, "run_targeted_selection", _fake_targeted)
    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: [AFFECTED_TEST_FILE])
    monkeypatch.setattr(executor_targeted_run, "run_whole_tree_tests", _fake_whole)
    monkeypatch.setattr(executor_targeted_run, "default_failure_loop", _fake_loop)

    fields = measure_targeted_executor_tests(
        str(repo),
        CLEAN_GIT_REPO,
        "success",
        fixer=FixRunner("claude-agent", "tier-1"),
        inputs=TargetedSelectionInputs(),
    )
    assert prompts_seen
    assert LISTED_TEST_ID in prompts_seen[0].failing_ids
    assert FAIL_MSG in prompts_seen[0].excerpts[LISTED_TEST_ID]
    assert fields["test_exit_code"] == 1


def test_execute_stage_pre_existing_listed_failure_allows_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(
        executor_targeted_run,
        "run_targeted_selection",
        lambda *_a: TestMeasurement(1.0, 1, 0, 0, 0, None, _passing_output(), mode="targeted", seconds=0.1),
    )
    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: [AFFECTED_TEST_FILE])
    monkeypatch.setattr(
        executor_targeted_run,
        "run_whole_tree_tests",
        lambda *_a, **_kw: whole_tree_tests.WholeTreeTestResult(
            status=STATUS_CLEARED_PRE_EXISTING,
            measurement=TestMeasurement(0.0, 0, 1, 0, 1, None, _failing_output(), mode="targeted", seconds=0.2),
            output=_failing_output(),
            failing_ids=(LISTED_TEST_ID,),
            pre_existing_ids=(LISTED_TEST_ID,),
            file_count=1,
            seconds=0.2,
        ),
    )

    fields = measure_targeted_executor_tests(str(repo), CLEAN_GIT_REPO, "success", inputs=TargetedSelectionInputs())
    assert fields["test_exit_code"] == 0
    assert fields["test_pass_rate"] == 1.0


def test_resolver_targeted_runs_listed_tests_and_handles_empty_selection_and_pre_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo = _init_repo(tmp_path)
    (repo / "src" / "untracked.py").write_text("X = 1\n", encoding="utf-8")
    commands: list[list[str]] = []

    def _run_cmd(args: list[str], cwd: str, env: Any = None, check: bool = False) -> subprocess.CompletedProcess[str]:
        commands.append(list(args))
        if args[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(args, 0, "?? src/untracked.py\0", "")
        if args[:2] == ["git", "add"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        if "-n" in args and LISTED_TEST_FILE in args:
            return subprocess.CompletedProcess(args, 1, _failing_output(), "")
        return subprocess.CompletedProcess(args, 0, _passing_output(), "")

    monkeypatch.setattr(review_loop_verify, "select_targeted_tests", lambda *_a: [AFFECTED_TEST_FILE])
    monkeypatch.setattr(
        whole_tree_tests,
        "BaseSnapshot",
        lambda *_a, **_kw: lambda _ids: RerunResult(True, (), True, _passing_output(), 0, 0.1, str(repo)),
    )

    tests_run = ReviewTestRun(targeted=True)
    lint_ok, tests_ok, error = _verify_targeted_tests(str(repo), 1, _run_cmd, tests_run)
    assert lint_ok and not tests_ok and error is not None
    assert LISTED_TEST_ID in error and FAIL_MSG in error
    assert any(cmd[:3] == ["git", "add", "--intent-to-add"] for cmd in commands)
    assert not any(cmd[:4] == ["uv", "run", "task", "test"] for cmd in commands)

    monkeypatch.setattr(
        whole_tree_tests,
        "BaseSnapshot",
        lambda *_a, **_kw: (
            lambda _ids: RerunResult(False, (LISTED_TEST_ID,), True, _failing_output(), 1, 0.1, str(repo))
        ),
    )
    caplog.set_level(logging.INFO)
    pre_existing_run = ReviewTestRun(targeted=True)
    lint_ok, tests_ok, error = _verify_targeted_tests(str(repo), 1, _run_cmd, pre_existing_run)
    assert lint_ok and tests_ok and error is None
    assert LISTED_TEST_ID in caplog.text

    monkeypatch.setattr(review_loop_verify, "select_targeted_tests", lambda *_a: [])
    empty_run = ReviewTestRun(targeted=True)
    lint_ok, tests_ok, error = _verify_targeted_tests(str(repo), 1, _run_cmd, empty_run)
    assert lint_ok and tests_ok and error is None
    assert empty_run.run_error == NO_TARGETED_TESTS_REASON


def test_resolver_without_targeted_switch_runs_same_commands_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    commands: list[list[str]] = []

    def _run_cmd(args: list[str], cwd: str, env: Any = None, check: bool = False) -> subprocess.CompletedProcess[str]:
        commands.append(list(args))
        if args[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(args, 0, " M src/mod.py\0", "")
        return subprocess.CompletedProcess(args, 0, _passing_output(), "")

    callbacks = VerifyCallbacks(
        run_cmd=_run_cmd,
        check_lockfile=lambda _d: None,
        run_markdown_gate=lambda *_a: MarkdownGateOutcome((), None),
    )
    lint_ok, tests_ok, error = _verify_tests(
        str(repo), 1, callbacks=callbacks, remote_ci_enabled=False, test_run=ReviewTestRun(targeted=False)
    )
    assert lint_ok and tests_ok and error is None
    assert any(cmd == ["uv", "run", "task", "test"] for cmd in commands)
    assert not any("-n" in cmd and LISTED_TEST_FILE in cmd for cmd in commands)


def test_combined_and_consolidated_tree_enforce_listed_tests_empty_selection_and_main_clearing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("hi\n", encoding="utf-8")
    checked_git(repo, "add", "docs/note.md")
    checked_git(repo, "commit", "-q", "-m", "doc change")

    monkeypatch.setattr(consolidated_verification, "_failed_lint", lambda _w: None)
    monkeypatch.setattr(streaming_landing, "_failed_lint", lambda _w: None)
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda *_a: frozenset({"docs/note.md"}))
    monkeypatch.setattr(local_tests, "select_targeted_tests", lambda *_a: [])
    monkeypatch.setattr(local_tests, "run_measurement", lambda *_a, **_kw: NOT_MEASURED)

    monkeypatch.setattr(
        whole_tree_tests,
        "run_whole_tree_tests",
        lambda *_a, **_kw: whole_tree_tests.WholeTreeTestResult(
            status=STATUS_FAILED,
            output=_failing_output(),
            failing_ids=(LISTED_TEST_ID,),
            file_count=1,
            seconds=0.3,
        ),
    )
    v_cons = _verify_targeted_tree(lambda _w: NOT_MEASURED, str(repo))
    assert not v_cons.tests_passed and LISTED_TEST_ID in v_cons.output_tail
    v_comb = _CombinedTreeVerifier("main", {})(str(repo), ())
    assert not v_comb.tests_passed and LISTED_TEST_ID in v_comb.output_tail

    monkeypatch.setattr(
        whole_tree_tests,
        "run_whole_tree_tests",
        lambda *_a, **_kw: whole_tree_tests.WholeTreeTestResult(
            status=STATUS_PASSED,
            output=_passing_output(),
            file_count=1,
            seconds=0.3,
        ),
    )
    v_cons_pass = _verify_targeted_tree(lambda _w: NOT_MEASURED, str(repo))
    assert v_cons_pass.tests_passed and not v_cons_pass.tests_measured
    v_comb_pass = _CombinedTreeVerifier("main", {})(str(repo), ())
    assert v_comb_pass.tests_passed and not v_comb_pass.tests_measured

    monkeypatch.setattr(
        whole_tree_tests,
        "run_whole_tree_tests",
        lambda *_a, **_kw: whole_tree_tests.WholeTreeTestResult(
            status=STATUS_CLEARED_PRE_EXISTING,
            output=_failing_output(),
            failing_ids=(LISTED_TEST_ID,),
            pre_existing_ids=(LISTED_TEST_ID,),
            file_count=1,
            seconds=0.3,
        ),
    )
    v_cons_pre = _verify_targeted_tree(lambda _w: NOT_MEASURED, str(repo))
    assert v_cons_pre.tests_passed and not v_cons_pre.tests_measured
    v_comb_pre = _CombinedTreeVerifier("main", {})(str(repo), ())
    assert v_comb_pre.tests_passed and not v_comb_pre.tests_measured


def test_real_env_overlay_and_base_snapshot_on_synthetic_git_repo(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "uv.lock").write_text("# lock\n", encoding="utf-8")
    seen_env: dict[str, str] = {}

    def _capture_session(
        argv: list[str], cwd: str, _timeout: float, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        seen_env.update(env)
        return subprocess.CompletedProcess(argv, 0, _passing_output(), "")

    result = run_whole_tree_tests(
        str(repo),
        options=WholeTreeRunOptions(runner=ShortSummaryRunner(_capture_session)),
    )
    assert result.status == STATUS_PASSED
    assert seen_env.get("UV_FROZEN") == "1"
    assert "-rfE" in seen_env.get("PYTEST_ADDOPTS", "")

    snapshot = BaseSnapshot(str(repo), "main")
    snap_env = snapshot.environment(str(repo))
    assert "GIT_DIR" not in snap_env
    assert "UV_PROJECT_ENVIRONMENT" in snap_env


def _resolver_repair_runner(state: dict[str, bool]) -> Any:
    def _run_cmd(args: list[str], cwd: str, env: Any = None, check: bool = False) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(args, 0, " M src/mod.py\0", "")
        if "-n" in args and LISTED_TEST_FILE in args:
            return subprocess.CompletedProcess(
                args,
                1 if state["listed_red"] else 0,
                _failing_output() if state["listed_red"] else _passing_output(),
                "",
            )
        if state["affected_red"]:
            return subprocess.CompletedProcess(args, 1, _failing_output(AFFECTED_TEST_ID, AFFECTED_FAIL_MSG), "")
        return subprocess.CompletedProcess(args, 0, _passing_output(), "")

    return _run_cmd


def test_resolver_repair_turn_prompt_fix_breaks_affected_and_exhaustion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    state = {"listed_red": True, "affected_red": False}
    run_cmd = _resolver_repair_runner(state)
    prompts: list[str] = []

    monkeypatch.setattr(review_loop_verify, "select_targeted_tests", lambda *_a: [AFFECTED_TEST_FILE])
    monkeypatch.setattr(
        whole_tree_tests,
        "BaseSnapshot",
        lambda *_a, **_kw: lambda _ids: RerunResult(True, (), True, _passing_output(), 0, 0.1, str(repo)),
    )
    monkeypatch.setattr(
        review_loop_verify,
        "resolver_test_verdict",
        lambda *_a, **_kw: SimpleNamespace(cleared=False, note="", test_runs=[]),
    )

    def _take_turn(prompt: str) -> tuple[_ResolverTurnAttempt, dict[str, Any] | None, list[dict[str, Any]]]:
        prompts.append(prompt)
        state["listed_red"] = False
        state["affected_red"] = len(prompts) == 1
        return _ResolverTurnAttempt([], None, ""), None, []

    tests_run = ReviewTestRun(targeted=True)
    repair = TestRepair(str(repo), 1, _take_turn, tests_run, prompt="Base prompt")
    result = repair.commit_repaired(
        [], lambda _raw: ((), "abc123", *_verify_targeted_tests(str(repo), 1, run_cmd, tests_run))
    )
    assert result.tests_ok and result.error is None
    assert len(prompts) == 2
    assert LISTED_TEST_ID in prompts[0] and FAIL_MSG in prompts[0]
    assert AFFECTED_TEST_ID in prompts[1] and AFFECTED_FAIL_MSG in prompts[1]
    assert load_rejected_attempt(str(repo), 1) is None

    state["listed_red"] = True
    state["affected_red"] = False
    exhausted_prompts: list[str] = []
    exhausted_run = ReviewTestRun(targeted=True)
    exhausted = TestRepair(
        str(repo),
        2,
        lambda p: (exhausted_prompts.append(p) or _ResolverTurnAttempt([], None, ""), None, []),
        exhausted_run,
        prompt="Base prompt",
    )
    red_result = exhausted.commit_repaired(
        [], lambda _raw: ((), "abc123", *_verify_targeted_tests(str(repo), 2, run_cmd, exhausted_run))
    )
    assert not red_result.tests_ok and red_result.error is not None
    assert LISTED_TEST_ID in red_result.error
    assert len(exhausted_prompts) == MAX_TEST_REPAIR_TURNS


def test_execute_stage_repair_exhausted_keeps_failed_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    turns: list[FixRequest] = []

    monkeypatch.setattr(
        executor_targeted_run,
        "run_targeted_selection",
        lambda *_a: TestMeasurement(1.0, 1, 0, 0, 0, None, _passing_output(), mode="targeted", seconds=0.1),
    )
    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: [AFFECTED_TEST_FILE])
    monkeypatch.setattr(
        executor_targeted_run,
        "run_whole_tree_tests",
        lambda *_a, **_kw: whole_tree_tests.WholeTreeTestResult(
            status=STATUS_FAILED,
            measurement=TestMeasurement(0.0, 0, 1, 0, 1, None, _failing_output(), mode="targeted", seconds=0.2),
            output=_failing_output(),
            failing_ids=(LISTED_TEST_ID,),
            excerpts={LISTED_TEST_ID: FAIL_MSG},
            file_count=1,
            seconds=0.2,
        ),
    )

    def _fake_loop(
        _workspace: str, _repo: Any, *, fixer: Any, first_run_seconds: float, run_selection: Any
    ) -> TestFailureLoop:
        ports = LoopPorts(
            run_selection=run_selection,
            rerun_ids=lambda ids, _env: RerunResult(False, ids, True, _failing_output(), 1, 0.1, str(repo)),
            base_rerun=lambda _ids: RerunResult(True, (), True, _passing_output(), 0, 0.1, str(repo)),
            record=lambda _ev: {"action_id": "ACT-1"},
            stage=STAGE_3,
            fix_turn=turns.append,
            ladder=("tier-1", "tier-2"),
            start_tier="tier-1",
        )
        return TestFailureLoop(ports)

    monkeypatch.setattr(executor_targeted_run, "default_failure_loop", _fake_loop)
    fields = measure_targeted_executor_tests(
        str(repo),
        CLEAN_GIT_REPO,
        "success",
        fixer=FixRunner("claude-agent", "tier-1"),
        inputs=TargetedSelectionInputs(),
    )
    assert len(turns) == 2
    assert fields["test_exit_code"] == 1
    assert fields["test_pass_rate"] == 0.0


def test_empty_affected_selection_with_red_listed_test_blocks_in_execute_and_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(executor_targeted_run, "run_targeted_selection", lambda *_a: NOT_MEASURED)
    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: [])
    monkeypatch.setattr(
        executor_targeted_run,
        "run_whole_tree_tests",
        lambda *_a, **_kw: whole_tree_tests.WholeTreeTestResult(
            status=STATUS_FAILED,
            measurement=TestMeasurement(0.0, 0, 1, 0, 1, None, _failing_output(), mode="targeted", seconds=0.2),
            output=_failing_output(),
            failing_ids=(LISTED_TEST_ID,),
            excerpts={LISTED_TEST_ID: FAIL_MSG},
            file_count=1,
            seconds=0.2,
        ),
    )
    monkeypatch.setattr(executor_targeted_run, "_run_failure_loop", lambda *_a, **_kw: None)

    fields = measure_targeted_executor_tests(str(repo), CLEAN_GIT_REPO, "success", inputs=TargetedSelectionInputs())
    assert fields["test_exit_code"] == 1
    assert fields.get("test_run_error") is None

    def _run_cmd(args: list[str], cwd: str, env: Any = None, check: bool = False) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(args, 0, " M docs/note.md\0", "")
        return subprocess.CompletedProcess(args, 1, _failing_output(), "")

    monkeypatch.setattr(review_loop_verify, "select_targeted_tests", lambda *_a: [])
    monkeypatch.setattr(
        whole_tree_tests,
        "BaseSnapshot",
        lambda *_a, **_kw: lambda _ids: RerunResult(True, (), True, _passing_output(), 0, 0.1, str(repo)),
    )
    tests_run = ReviewTestRun(targeted=True)
    lint_ok, tests_ok, error = _verify_targeted_tests(str(repo), 1, _run_cmd, tests_run)
    assert lint_ok and not tests_ok and error is not None
    assert LISTED_TEST_ID in error and FAIL_MSG in error
    assert tests_run.run_error is None


def test_execute_stage_cleared_pre_existing_rerun_with_empty_selection_and_log_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_repo(tmp_path)
    calls = {"count": 0}

    def _fake_whole(*_a: Any, **_kw: Any) -> whole_tree_tests.WholeTreeTestResult:
        calls["count"] += 1
        if calls["count"] == 1:
            return whole_tree_tests.WholeTreeTestResult(
                status=STATUS_FAILED,
                measurement=TestMeasurement(0.0, 0, 1, 0, 1, None, _failing_output(), mode="targeted", seconds=0.2),
                output=_failing_output(),
                failing_ids=(LISTED_TEST_ID,),
                excerpts={LISTED_TEST_ID: FAIL_MSG},
                file_count=1,
                seconds=0.2,
            )
        return whole_tree_tests.WholeTreeTestResult(
            status=STATUS_CLEARED_PRE_EXISTING,
            measurement=TestMeasurement(0.0, 0, 1, 0, 1, None, _failing_output(), mode="targeted", seconds=0.2),
            output=_failing_output(),
            failing_ids=(LISTED_TEST_ID,),
            pre_existing_ids=(LISTED_TEST_ID,),
            file_count=1,
            seconds=0.2,
        )

    def _fake_loop(
        _workspace: str, _repo: Any, *, fixer: Any, first_run_seconds: float, run_selection: Any
    ) -> TestFailureLoop:
        ports = LoopPorts(
            run_selection=run_selection,
            rerun_ids=lambda ids, _env: RerunResult(False, ids, True, _failing_output(), 1, 0.1, str(repo)),
            base_rerun=lambda _ids: RerunResult(True, (), True, _passing_output(), 0, 0.1, str(repo)),
            record=lambda _ev: {"action_id": "ACT-1"},
            stage=STAGE_3,
            fix_turn=lambda _req: None,
            ladder=("tier-1",),
            start_tier="tier-1",
        )
        return TestFailureLoop(ports)

    monkeypatch.setattr(executor_targeted_run, "run_targeted_selection", lambda *_a: NOT_MEASURED)
    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: [])
    monkeypatch.setattr(executor_targeted_run, "run_whole_tree_tests", _fake_whole)
    monkeypatch.setattr(executor_targeted_run, "default_failure_loop", _fake_loop)

    fields = measure_targeted_executor_tests(
        str(repo),
        CLEAN_GIT_REPO,
        "success",
        fixer=FixRunner("claude-agent", "tier-1"),
        inputs=TargetedSelectionInputs(),
    )
    assert fields["test_exit_code"] == 0
    assert fields["test_run_error"] == NO_TARGETED_TESTS_REASON

    monkeypatch.undo()
    monkeypatch.setattr(executor_targeted_run, "run_targeted_selection", lambda *_a: NOT_MEASURED)
    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: [])
    monkeypatch.setattr(
        whole_tree_tests,
        "measure_command",
        lambda *_a, **_kw: TestMeasurement(1.0, 1, 0, 0, 0, None, _passing_output(), mode="targeted", seconds=0.4),
    )
    capsys.readouterr()
    measure_targeted_executor_tests(str(repo), CLEAN_GIT_REPO, "success", inputs=TargetedSelectionInputs())
    assert "Whole-tree tests: 1 file(s) in 0.4s" in capsys.readouterr().out


def test_resolver_untracked_registration_uses_resolver_pathspec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    status_commands: list[list[str]] = []

    def _run_cmd(args: list[str], cwd: str, env: Any = None, check: bool = False) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "status"]:
            status_commands.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, _passing_output(), "")

    monkeypatch.setattr(review_loop_verify, "select_targeted_tests", lambda *_a: [])
    lint_ok, tests_ok, error = _verify_targeted_tests(str(repo), 1, _run_cmd, ReviewTestRun(targeted=True))
    assert lint_ok and tests_ok and error is None
    assert len(status_commands) >= 2
    assert all(cmd[-len(_RESOLVER_PATHSPEC) :] == _RESOLVER_PATHSPEC for cmd in status_commands)


def test_unmeasurable_on_main_blocks_in_all_three_places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)

    def _unmeasurable(_ids: Any) -> RerunResult:
        return RerunResult(False, (), False, "", None, 0.0, str(repo))

    monkeypatch.setattr(whole_tree_tests, "BaseSnapshot", lambda *_a, **_kw: _unmeasurable)
    monkeypatch.setattr(
        whole_tree_tests,
        "measure_command",
        lambda *_a, **_kw: TestMeasurement(0.0, 0, 1, 0, 1, None, _failing_output(), mode="targeted", seconds=0.2),
    )

    monkeypatch.setattr(executor_targeted_run, "run_targeted_selection", lambda *_a: NOT_MEASURED)
    monkeypatch.setattr(executor_targeted_run, "select_targeted_tests", lambda *_a: [])
    monkeypatch.setattr(executor_targeted_run, "_run_failure_loop", lambda *_a, **_kw: None)
    fields = measure_targeted_executor_tests(str(repo), CLEAN_GIT_REPO, "success", inputs=TargetedSelectionInputs())
    assert fields["test_exit_code"] == 1

    def _run_cmd(args: list[str], cwd: str, env: Any = None, check: bool = False) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 1, _failing_output(), "")

    monkeypatch.setattr(review_loop_verify, "select_targeted_tests", lambda *_a: [])
    lint_ok, tests_ok, error = _verify_targeted_tests(str(repo), 1, _run_cmd, ReviewTestRun(targeted=True))
    assert lint_ok and not tests_ok and error is not None

    monkeypatch.setattr(consolidated_verification, "_failed_lint", lambda _w: None)
    monkeypatch.setattr(streaming_landing, "_failed_lint", lambda _w: None)
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda *_a: frozenset())
    monkeypatch.setattr(local_tests, "select_targeted_tests", lambda *_a: [])
    monkeypatch.setattr(local_tests, "run_measurement", lambda *_a, **_kw: NOT_MEASURED)
    v_cons = _verify_targeted_tree(lambda _w: NOT_MEASURED, str(repo))
    assert not v_cons.tests_passed
    v_comb = _CombinedTreeVerifier("main", {})(str(repo), ())
    assert not v_comb.tests_passed
