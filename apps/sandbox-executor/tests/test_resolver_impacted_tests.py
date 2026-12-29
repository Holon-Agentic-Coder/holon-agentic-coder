from __future__ import annotations

import argparse
import functools
import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import resolver_doc_only, resolver_test_failure, review_loop, review_loop_verify
from sandbox_executor.entrypoint.failure_records import RecordRequest
from sandbox_executor.entrypoint.rejected_attempt import load_rejected_attempt
from sandbox_executor.entrypoint.resolver_test_failure import ResolverTestVerdict
from sandbox_executor.entrypoint.review_failure_detail import MESSAGE_MAX_CHARS
from sandbox_executor.entrypoint.review_loop_prompt import FindingRow, _build_resolver_prompt
from sandbox_executor.entrypoint.review_markdown_gate import MarkdownGateOutcome
from sandbox_executor.entrypoint.targeted_test_mode import (
    NO_TARGETED_TESTS_REASON,
    NOT_MEASURED,
    PYTEST_NO_TESTS_COLLECTED_EXIT,
    TEST_MODE_FULL,
    TEST_MODE_TARGETED,
    ReviewTestRun,
)
from sandbox_executor.entrypoint.test_failure_classify import FailureClass
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS, drained
from sandbox_executor.last_test_run import (
    MAX_NAMED_FAILURES,
    FailedTests,
    forget_test_runs,
    last_failed_tests,
    ran_tests,
)
from sandbox_executor.resolver_result import (
    RAN_FULL_SUITE_KEY,
    RAN_TEST_FILES_KEY,
    RESOLVER_TEST_RUN_KEYS,
    TEST_RUNS_KEY,
    read_container_resolver_result,
)
from sandbox_executor.test_slots import SLOT_DIR_NAME


@pytest.fixture(autouse=True)
def _no_leaked_pre_push_runs() -> Iterator[None]:
    RESOLVER_PRE_PUSH_RUNS.clear()
    forget_test_runs()
    yield
    RESOLVER_PRE_PUSH_RUNS.clear()
    forget_test_runs()


CHANGED_STATUS = " M pkg/widget.py\0"
FULL_SUITE = ["uv", "run", "task", "test"]
UNIT_MARKERS = ["-m", "not integration_test and not stress"]
IMPACTED_RUN = ["uv", "run", "pytest", *UNIT_MARKERS, "tests/test_widget.py"]
DISPOSITIONS_PATH = "/tmp/dispositions.json"


def _repo_with_impacted_test(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pkg" / "widget.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests" / "test_widget.py").write_text("import pkg.widget\n", encoding="utf-8")
    return repo


def _finding(path: str) -> FindingRow:
    return FindingRow(
        id="F1",
        severity="important",
        path=path,
        line=1,
        reviewers=(1,),
        summary="stale value",
        recommendation="bump the value",
    )


class _RecordingRunCmd:
    def __init__(self, *, status_output: str, test_returncode: int = 0, test_output: str = "") -> None:
        self.status_output = status_output
        self.test_returncode = test_returncode
        self.test_output = test_output
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(tuple(args))
        if tuple(args)[:2] == ("git", "status"):
            return subprocess.CompletedProcess(args, 0, stdout=self.status_output, stderr="")
        return subprocess.CompletedProcess(args, self.test_returncode, stdout=self.test_output, stderr="")

    def uv_runs(self) -> list[list[str]]:
        return [list(call) for call in self.calls if call[0] == "uv"]


def _callbacks(runner: _RecordingRunCmd) -> review_loop_verify.VerifyCallbacks:
    return review_loop_verify.VerifyCallbacks(
        run_cmd=runner,
        check_lockfile=lambda _repo: None,
        run_markdown_gate=lambda *args, **kwargs: None,
    )


def test_resolver_prompt_names_the_targeted_impacted_command(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    prompt = _build_resolver_prompt(
        str(repo), "intent-branch", 1, [_finding("pkg/widget.py")], DISPOSITIONS_PATH, touch_set=("pkg/widget.py",)
    )
    assert "uv run pytest -m 'not integration_test and not stress' tests/test_widget.py" in prompt


def test_resolver_prompt_is_unchanged_when_no_impacted_test_matches(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    findings = [_finding("docs/readme.md")]
    with_unlinked_repo = _build_resolver_prompt(
        str(repo), "intent-branch", 1, findings, DISPOSITIONS_PATH, touch_set=("docs/readme.md",)
    )
    without_impacted_context = _build_resolver_prompt(
        str(empty), "intent-branch", 1, findings, DISPOSITIONS_PATH, touch_set=("docs/readme.md",)
    )
    assert with_unlinked_repo.replace(str(repo), str(empty)) == without_impacted_context
    assert "tests/test_widget.py" not in with_unlinked_repo


def test_verify_tests_runs_the_targeted_command_when_remote_ci_active(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True)
    assert outcome == (True, True, None)
    assert IMPACTED_RUN in runner.uv_runs()
    assert FULL_SUITE not in runner.uv_runs()


def test_impacted_run_carries_the_unit_marker_selection(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True)
    gate = runner.uv_runs()[0]
    assert gate[:3] == ["uv", "run", "pytest"]
    assert gate[3 : 3 + len(UNIT_MARKERS)] == UNIT_MARKERS


def test_impacted_path_discovery_shares_the_documentation_status_parser(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    review_loop_verify._changed_worktree_paths(str(repo), runner)
    assert list(runner.calls[0][:6]) == ["git", "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames"]


def test_changed_worktree_paths_keep_every_status_path_and_drop_duplicates(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=" M pkg/widget.py\0?? tests/test_widget.py\0 M pkg/widget.py\0")
    assert review_loop_verify._changed_worktree_paths(str(repo), runner) == ("pkg/widget.py", "tests/test_widget.py")


def test_verify_tests_falls_back_to_full_suite_when_nothing_matches(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output="")
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True)
    assert outcome == (True, True, None)
    assert runner.uv_runs() == [FULL_SUITE]


def test_remote_ci_flag_off_falls_back_to_full_suite(tmp_path: Path, monkeypatch) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    monkeypatch.setenv("HOLON_DISABLE_REMOTE_CI", "1")
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=None)
    assert outcome == (True, True, None)
    assert runner.uv_runs() == [FULL_SUITE]


def test_injected_remote_ci_disabled_falls_back_to_full_suite(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=False)
    assert outcome == (True, True, None)
    assert runner.uv_runs() == [FULL_SUITE]


def test_targeted_failure_routes_through_resolver_test_verdict(tmp_path: Path, monkeypatch) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(
        status_output=CHANGED_STATUS,
        test_returncode=1,
        test_output="FAILED tests/test_widget.py::test_widget - assert 1 == 2\n1 failed in 0.1s\n",
    )
    monkeypatch.setattr(
        review_loop_verify,
        "resolver_test_verdict",
        lambda _repo, _result, _first_run: ResolverTestVerdict(False, "failure is pre-existing on the base"),
    )
    _, tests_ok, message = review_loop_verify._verify_tests(
        str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True
    )
    assert tests_ok is False
    assert "pre-existing on the base" in (message or "")
    assert IMPACTED_RUN in runner.uv_runs()


def _slots_in(repo: Path) -> list[str]:
    root = repo / ".git" / SLOT_DIR_NAME
    return sorted(os.listdir(root)) if root.exists() else []


def test_verify_tests_holds_and_releases_slot_for_full_suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")
    slots_during_uv: list[list[str]] = []

    def run_cmd(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(args, 0, stdout=CHANGED_STATUS, stderr="")
        if args[0] == "uv":
            slots_during_uv.append(_slots_in(repo))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    callbacks = review_loop_verify.VerifyCallbacks(
        run_cmd=run_cmd, check_lockfile=lambda _repo: None, run_markdown_gate=lambda *a, **k: None
    )
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=callbacks, remote_ci_enabled=False)

    assert outcome == (True, True, None)
    assert slots_during_uv == [["slot-0"]]
    assert _slots_in(repo) == []


def test_verify_tests_releases_slot_when_full_suite_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")
    slots_during_uv: list[list[str]] = []

    def run_cmd(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(args, 0, stdout=CHANGED_STATUS, stderr="")
        if args[0] == "uv":
            slots_during_uv.append(_slots_in(repo))
            raise RuntimeError("boom")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    callbacks = review_loop_verify.VerifyCallbacks(
        run_cmd=run_cmd, check_lockfile=lambda _repo: None, run_markdown_gate=lambda *a, **k: None
    )
    with pytest.raises(RuntimeError, match="boom"):
        review_loop_verify._verify_tests(str(repo), 1, callbacks=callbacks, remote_ci_enabled=False)

    assert slots_during_uv == [["slot-0"]]
    assert _slots_in(repo) == []


def test_verify_tests_takes_no_slot_for_targeted_impacted_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")
    slots_during_uv: list[list[str]] = []

    def run_cmd(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(args, 0, stdout=CHANGED_STATUS, stderr="")
        if args[0] == "uv":
            slots_during_uv.append(_slots_in(repo))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    callbacks = review_loop_verify.VerifyCallbacks(
        run_cmd=run_cmd, check_lockfile=lambda _repo: None, run_markdown_gate=lambda *a, **k: None
    )
    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=callbacks, remote_ci_enabled=True)

    assert outcome == (True, True, None)
    assert slots_during_uv == [[]]
    assert not (repo / ".git" / SLOT_DIR_NAME).exists()


FULL_SUITE_REQUEST = "uv run task test"
NAMED_TEST = "tests/test_named.py"
NAMED_RUN = ["uv", "run", "pytest", *UNIT_MARKERS, NAMED_TEST, "tests/test_widget.py"]
WIDGET_TEST_ID = "tests/test_widget.py::test_widget"
FAILING_OUTPUT = f"FAILED {WIDGET_TEST_ID} - assert 1 == 2\n1 failed in 0.1s\n"


def _targeted_run(*named_paths: str) -> ReviewTestRun:
    run = ReviewTestRun(targeted=True, named_paths=named_paths)
    assert run.outcome_fields() == {"test_mode": TEST_MODE_FULL}
    return run


def test_resolver_prompt_is_byte_identical_without_the_review_flag(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    findings = [_finding("pkg/widget.py"), FindingRow("FIND-CI-1", "critical", "", 0, (1,), "ci failed", "fix it")]
    inputs = (str(repo), "intent-branch", 1, findings, DISPOSITIONS_PATH)

    plain = _build_resolver_prompt(*inputs, touch_set=("pkg/widget.py",))

    assert _build_resolver_prompt(*inputs, touch_set=("pkg/widget.py",), targeted_tests=False) == plain
    assert _build_resolver_prompt(*inputs, touch_set=("pkg/widget.py",), targeted_tests="true") == plain
    assert "- `applied`: fix the code in the working tree so `uv run task lint` and `uv run task test` pass.\n" in plain
    assert "locally with `uv run task lint` and `uv run task test` before marking `applied`.\n" in plain
    assert "- For fast iteration, run the AST-impacted tests for this change first with " in plain


def test_targeted_resolver_prompt_names_only_the_targeted_tests(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    (repo / NAMED_TEST).write_text("def test_named():\n    assert True\n", encoding="utf-8")
    findings = [
        _finding("pkg/widget.py"),
        _finding(NAMED_TEST),
        FindingRow("FIND-CI-1", "critical", "", 0, (1,), "ci failed", "fix it"),
    ]

    prompt = _build_resolver_prompt(
        str(repo), "intent-branch", 1, findings, DISPOSITIONS_PATH, touch_set=("pkg/widget.py",), targeted_tests=True
    )

    assert f"uv run pytest -m 'not integration_test and not stress' {NAMED_TEST} tests/test_widget.py" in prompt
    assert "so `uv run task lint` and the targeted tests named below pass.\n" in prompt
    assert "locally with `uv run task lint` and the targeted tests named below before marking `applied`.\n" in prompt
    assert "never run the complete test suite here, because merge-request CI runs every test" in prompt
    assert FULL_SUITE_REQUEST not in prompt
    assert "For fast iteration" not in prompt


def test_targeted_resolver_prompt_says_so_when_no_targeted_test_exists(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)

    prompt = _build_resolver_prompt(
        str(repo), "intent-branch", 1, [_finding("docs/readme.md")], DISPOSITIONS_PATH, targeted_tests=True
    )

    assert "- No targeted tests were found for these findings, so run no tests; never run the complete" in prompt
    assert FULL_SUITE_REQUEST not in prompt
    assert "uv run pytest" not in prompt


@pytest.mark.parametrize("remote_ci_enabled", [True, False, None])
def test_targeted_verification_runs_only_the_targeted_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote_ci_enabled: bool | None
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    (repo / NAMED_TEST).write_text("def test_named():\n    assert True\n", encoding="utf-8")
    monkeypatch.setenv("HOLON_DISABLE_REMOTE_CI", "1")
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    tests = _targeted_run(NAMED_TEST, "../outside/test_escape.py", "-ptests.plugin")

    outcome = review_loop_verify._verify_tests(
        str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=remote_ci_enabled, test_run=tests
    )

    assert outcome == (True, True, None)
    assert runner.uv_runs() == [NAMED_RUN]
    fields = tests.outcome_fields()
    assert (fields["test_mode"], set(fields)) == (TEST_MODE_TARGETED, {"test_mode", "test_seconds"})
    assert fields["test_seconds"] >= 0.0


def test_targeted_verification_takes_no_full_suite_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)

    review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), test_run=_targeted_run())

    assert runner.uv_runs() == [IMPACTED_RUN]
    assert not (repo / ".git" / SLOT_DIR_NAME).exists()


@pytest.mark.parametrize("status_output", ["", " M docs/readme.md\0"])
def test_empty_targeted_selection_is_not_measured_and_starts_no_test(tmp_path: Path, status_output: str) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    (repo / "tests" / "test_markdown_hygiene.py").write_text("def test_scan():\n    assert True\n", encoding="utf-8")
    runner = _RecordingRunCmd(status_output=status_output)
    tests = _targeted_run("tests/test_missing.py")

    outcome = review_loop_verify._verify_tests(
        str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=False, test_run=tests
    )

    assert outcome == (True, True, None)
    assert runner.uv_runs() == []
    assert tests.outcome_fields() == {
        "test_mode": TEST_MODE_TARGETED,
        "test_seconds": 0.0,
        "test_run_error": NO_TARGETED_TESTS_REASON,
    }


def test_targeted_run_that_collects_no_test_is_not_measured_without_a_fallback(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(
        status_output=CHANGED_STATUS, test_returncode=PYTEST_NO_TESTS_COLLECTED_EXIT, test_output="no tests ran"
    )
    tests = _targeted_run()

    outcome = review_loop_verify._verify_tests(
        str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=False, test_run=tests
    )

    assert outcome == (True, True, None)
    assert runner.uv_runs() == [IMPACTED_RUN]
    assert tests.outcome_fields()["test_run_error"] == NO_TARGETED_TESTS_REASON


def test_full_mode_run_that_collects_no_test_still_fails_verification(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS, test_returncode=PYTEST_NO_TESTS_COLLECTED_EXIT)
    tests = ReviewTestRun()

    _, tests_ok, _ = review_loop_verify._verify_tests(
        str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True, test_run=tests
    )

    assert tests_ok is False
    assert tests.outcome_fields()["test_mode"] == TEST_MODE_FULL
    assert "test_run_error" not in tests.outcome_fields()


def test_failing_targeted_verification_reruns_the_same_targeted_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS, test_returncode=1, test_output=FAILING_OUTPUT)
    selections: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    loops: list[dict[str, Any]] = []
    monkeypatch.setattr(
        review_loop_verify,
        "measure_selection",
        lambda *args, **kwargs: selections.append((args, kwargs)) or (NOT_MEASURED, ""),
    )
    monkeypatch.setattr(
        resolver_test_failure, "resolver_failure_loop", lambda _repo_dir, **selection: loops.append(selection)
    )
    tests = _targeted_run(NAMED_TEST)

    _, tests_ok, message = review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), test_run=tests)
    loops[0]["run_selection"]()

    assert tests_ok is False
    assert "Resolver pre-push test failed" in (message or "")
    assert runner.uv_runs() == [IMPACTED_RUN]
    assert selections == [((str(repo),), {"targeted": (["pkg/widget.py"], [NAMED_TEST])})]
    assert tests.outcome_fields()["test_mode"] == TEST_MODE_TARGETED


@pytest.mark.parametrize(
    ("status", "classification", "refusal"),
    [
        ("blocked", FailureClass.PRE_EXISTING.value, None),
        ("flaky_passed", FailureClass.FLAKY.value, "unused"),
    ],
)
def test_cleared_failure_reports_the_failure_loop_selection_reruns_outside_the_pre_push_seconds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    classification: str,
    refusal: str | None,
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS, test_returncode=1, test_output=FAILING_OUTPUT)
    rerun_seconds = 40.0
    measurement = TestMeasurement(0.0, 0, 1, 0, 1, None, "", mode=TEST_MODE_TARGETED, seconds=rerun_seconds)
    selection_rerun = {"source": "selection_rerun", "test_mode": TEST_MODE_TARGETED, "test_seconds": rerun_seconds}
    outcome_obj = LoopOutcome(
        status, measurement, classification, failing_ids=(WIDGET_TEST_ID,), test_runs=[selection_rerun]
    )
    loop = SimpleNamespace(ports=SimpleNamespace(base_rerun=None), run=lambda _first, _output, _ids: outcome_obj)
    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", lambda _repo_dir, **_selection: loop)
    monkeypatch.setattr(resolver_test_failure, "pre_existing_refusal_reason", lambda *_args: refusal)
    monkeypatch.setattr(resolver_test_failure, "_first_session_refusal", lambda *_args: (None, ()))
    tests = _targeted_run()

    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), test_run=tests)

    assert outcome == (True, True, None)
    assert tests.outcome_fields()["test_seconds"] < rerun_seconds
    assert drained(RESOLVER_PRE_PUSH_RUNS) == [
        {**selection_rerun, "cleared_failures": [WIDGET_TEST_ID]},
        {RAN_TEST_FILES_KEY: ["tests/test_widget.py"]},
    ]


def test_full_mode_failure_diagnosis_keeps_its_single_argument_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS, test_returncode=1, test_output=FAILING_OUTPUT)
    loops: list[tuple[Any, ...]] = []
    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", lambda *args: loops.append(args))

    review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=False)

    assert loops == [(str(repo),)]
    assert runner.uv_runs() == [FULL_SUITE]


def test_default_resolver_failure_loop_binds_the_given_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        resolver_test_failure, "run_git", lambda args, **_: subprocess.CompletedProcess(args, 0, stdout="b", stderr="")
    )

    def targeted_selection() -> Any:
        return NOT_MEASURED, ""

    loop = resolver_test_failure._default_resolver_failure_loop(str(tmp_path), run_selection=targeted_selection)

    assert loop.ports.run_selection is targeted_selection
    assert resolver_test_failure._default_resolver_failure_loop(str(tmp_path)).ports.run_selection.args == (
        str(tmp_path),
    )


@pytest.fixture
def resolver_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS)
    prompts: list[str] = []
    findings_file, result_file = tmp_path / "findings.json", tmp_path / "result.json"
    findings_file.write_text(
        json.dumps([{"id": "F1", "severity": "important", "path": "pkg/widget.py", "line": 1, "summary": "stale"}]),
        encoding="utf-8",
    )
    applied = [{"id": "F1", "disposition": "applied", "rejection_reason": None}]
    head = subprocess.CompletedProcess([], 0, stdout="1" * 40, stderr="")
    monkeypatch.setattr(review_loop, "run_cmd", runner)
    monkeypatch.setattr(review_loop, "_checked", lambda *_args, **_kwargs: head)
    monkeypatch.setattr(review_loop, "check_lockfile", lambda _repo: None)
    monkeypatch.setattr(review_loop, "run_markdown_gate", lambda *_args, **_kwargs: MarkdownGateOutcome())
    monkeypatch.setattr(
        review_loop,
        "_run_resolver_agent",
        lambda _repo, _agent, _model, prompt, _path: prompts.append(prompt) or applied,
    )
    monkeypatch.setattr(review_loop, "_RESOLVER_TESTS", ReviewTestRun())

    def run(**flags: Any) -> dict[str, Any]:
        args = argparse.Namespace(
            findings_file=str(findings_file),
            result_file=str(result_file),
            iteration=1,
            dry_run=False,
            target="my-branch",
            json=False,
            **flags,
        )
        with pytest.raises(SystemExit):
            review_loop._run_resolver_mode(args, str(repo), "my-branch", "my-agent", "test-model")
        return json.loads(result_file.read_text(encoding="utf-8"))

    return SimpleNamespace(run=run, runner=runner, prompts=prompts)


def test_resolver_mode_with_the_review_flag_runs_and_reports_targeted_tests(
    resolver_mode: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOLON_DISABLE_REMOTE_CI", "1")

    outcome = resolver_mode.run(targeted_review_tests=True)

    assert [run for run in resolver_mode.runner.uv_runs() if run[:4] != ["uv", "run", "task", "lint"]] == [IMPACTED_RUN]
    assert FULL_SUITE_REQUEST not in resolver_mode.prompts[0]
    assert (outcome["tests_passed"], outcome["test_mode"]) == (True, TEST_MODE_TARGETED)
    assert outcome["test_seconds"] >= 0.0
    assert set(outcome) >= {"test_mode", "test_seconds"}
    assert (review_loop._RESOLVER_TESTS.targeted, review_loop._RESOLVER_TESTS.named_paths) == (False, ())


@pytest.mark.parametrize("flags", [{}, {"targeted_review_tests": False}, {"targeted_review_tests": "true"}])
def test_resolver_mode_without_the_review_flag_keeps_the_full_suite(
    resolver_mode: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, flags: dict[str, Any]
) -> None:
    monkeypatch.setenv("HOLON_DISABLE_REMOTE_CI", "1")

    outcome = resolver_mode.run(**flags)

    assert FULL_SUITE in resolver_mode.runner.uv_runs()
    assert IMPACTED_RUN not in resolver_mode.runner.uv_runs()
    assert "`uv run task lint` and `uv run task test` pass" in resolver_mode.prompts[0]
    assert (outcome["tests_passed"], outcome["test_mode"]) == (True, TEST_MODE_FULL)
    assert "test_run_error" not in outcome


def test_resolver_outcome_keys_cross_to_the_host_through_an_allow_list() -> None:
    not_measured = ReviewTestRun(targeted=True)
    not_measured.record_not_measured()
    container_fields = not_measured.outcome_fields()
    payload = {"resolver": True, "dispositions": [], **container_fields, "test_command": "uv run task test"}

    parsed = read_container_resolver_result(payload, 0, "sha")

    assert (*container_fields, TEST_RUNS_KEY) == RESOLVER_TEST_RUN_KEYS
    assert parsed.test_run == container_fields
    assert read_container_resolver_result({"resolver": True, "dispositions": []}, 0, "sha").test_run == {}


SCAN_TEST = resolver_doc_only._REPO_WIDE_SCAN_TESTS[0]
SCAN_ID = f"{SCAN_TEST}::test_scan"
WIDGET_ID = "tests/test_widget.py::test_widget"


def _failing_output(*test_ids: str, noise: str = "") -> str:
    failed = "".join(f"FAILED {test_id} - assert 1 == 2\n" for test_id in test_ids)
    return f"{noise}{failed}{len(test_ids)} failed in 0.1s\n"


@pytest.mark.parametrize("path", ["targeted", "impacted", "full"])
def test_a_failing_pre_push_run_records_its_tests_and_a_pass_of_the_same_run_clears_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    monkeypatch.setattr(
        review_loop_verify, "resolver_test_verdict", lambda *_, **_selection: ResolverTestVerdict(False, "")
    )
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS, test_returncode=1, test_output=_failing_output(WIDGET_ID))

    verify = functools.partial(
        review_loop_verify._verify_tests,
        str(repo),
        1,
        callbacks=_callbacks(runner),
        remote_ci_enabled=path != "full",
    )

    assert verify(test_run=_targeted_run() if path == "targeted" else None)[1] is False
    assert last_failed_tests() == FailedTests((WIDGET_ID,))

    runner.test_returncode, runner.test_output = 0, "1 passed in 0.1s\n"
    assert verify(test_run=_targeted_run() if path == "targeted" else None) == (True, True, None)
    assert last_failed_tests() is None
    assert runner.uv_runs() == [FULL_SUITE if path == "full" else IMPACTED_RUN] * 2


def test_a_pass_of_the_impacted_tests_keeps_the_name_of_another_failed_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    monkeypatch.setattr(
        review_loop_verify, "resolver_test_verdict", lambda *_, **_selection: ResolverTestVerdict(False, "")
    )
    full = _RecordingRunCmd(status_output=CHANGED_STATUS, test_returncode=1, test_output=_failing_output(SCAN_ID))
    review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(full), remote_ci_enabled=False, test_run=None)

    assert review_loop_verify._verify_tests(
        str(repo),
        1,
        callbacks=_callbacks(_RecordingRunCmd(status_output=CHANGED_STATUS)),
        remote_ci_enabled=True,
        test_run=None,
    ) == (True, True, None)

    assert last_failed_tests() == FailedTests((SCAN_ID,))


def test_a_targeted_pre_push_run_without_a_test_is_not_recorded(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    no_test_collected = _RecordingRunCmd(status_output=CHANGED_STATUS, test_returncode=PYTEST_NO_TESTS_COLLECTED_EXIT)

    assert review_loop_verify._verify_tests(
        str(repo), 1, callbacks=_callbacks(no_test_collected), remote_ci_enabled=True, test_run=_targeted_run()
    ) == (True, True, None)
    assert review_loop_verify._verify_tests(
        str(repo),
        1,
        callbacks=_callbacks(_RecordingRunCmd(status_output="")),
        remote_ci_enabled=True,
        test_run=_targeted_run(),
    ) == (True, True, None)

    assert not ran_tests()


def test_a_cleared_pre_push_failure_leaves_no_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    monkeypatch.setattr(
        review_loop_verify,
        "resolver_test_verdict",
        lambda _repo, _result, _first_run: ResolverTestVerdict(True, "pre-existing on the base"),
    )
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS, test_returncode=1, test_output=_failing_output(WIDGET_ID))

    assert review_loop_verify._verify_tests(
        str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True, test_run=None
    ) == (True, True, None)

    assert ran_tests() and last_failed_tests() is None


def test_a_repeat_that_leaves_the_failed_tests_out_does_not_clear_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS, test_returncode=1, test_output=_failing_output(WIDGET_ID))

    def repeats_without_the_failure(_repo: str, _result: Any, first_run: Any) -> ResolverTestVerdict:
        runner.test_returncode, runner.test_output = 0, "3 passed in 0.1s\n"
        assert first_run.repeat(RecordRequest(left_out=(WIDGET_ID,))).passed
        return ResolverTestVerdict(False, "")

    monkeypatch.setattr(review_loop_verify, "resolver_test_verdict", repeats_without_the_failure)

    assert (
        review_loop_verify._verify_tests(
            str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True, test_run=None
        )[1]
        is False
    )

    assert last_failed_tests() == FailedTests((WIDGET_ID,))


def test_a_failing_documentation_scan_keeps_its_names_when_the_output_is_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    (repo / SCAN_TEST).parent.mkdir(parents=True)
    (repo / SCAN_TEST).write_text("def test_scan():\n    assert True\n", encoding="utf-8")
    monkeypatch.setattr(
        review_loop_verify, "resolver_test_verdict", lambda *_, **_selection: ResolverTestVerdict(False, "")
    )
    many_ids = [f"{SCAN_ID}[page-{number}]" for number in range(MAX_NAMED_FAILURES + 5)]
    output = _failing_output(*many_ids, noise="E   a very long line\n" * 5000)
    runner = _RecordingRunCmd(status_output=" M NOTES.md\0", test_returncode=1, test_output=output)

    lint_ok, tests_ok, message = review_loop_verify._verify_tests(
        str(repo), 1, callbacks=_callbacks(runner), remote_ci_enabled=True, test_run=None
    )

    assert (lint_ok, tests_ok) == (True, False) and message is not None
    assert runner.uv_runs() == [["uv", "run", "pytest", "-q", SCAN_TEST]]
    assert len(message) <= MESSAGE_MAX_CHARS < len(output)
    recorded = last_failed_tests()
    assert recorded is not None and recorded.omitted == len(many_ids) - len(recorded.names)
    assert all(name in message for name in recorded.names)
    rejected = load_rejected_attempt(str(repo), 1)
    assert rejected is not None and rejected.failed_tests == tuple(many_ids)


def _passed_verification(repo: Path, status_output: str = CHANGED_STATUS, **verification: Any) -> list[dict[str, Any]]:
    runner = _RecordingRunCmd(status_output=status_output, test_output="1 passed in 0.1s\n")

    assert review_loop_verify._verify_tests(str(repo), 2, callbacks=_callbacks(runner), **verification) == (
        True,
        True,
        None,
    )
    return drained(RESOLVER_PRE_PUSH_RUNS)


def test_a_targeted_pass_reports_exactly_the_test_files_its_command_named(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    (repo / NAMED_TEST).write_text("def test_named():\n    assert True\n", encoding="utf-8")

    reported = _passed_verification(repo, test_run=_targeted_run(NAMED_TEST, "-ptests.plugin"))

    assert reported == [{RAN_TEST_FILES_KEY: [NAMED_TEST, "tests/test_widget.py"]}]
    assert reported[0][RAN_TEST_FILES_KEY] == NAMED_RUN[-2:]


@pytest.mark.parametrize(
    ("remote_ci_enabled", "expected"),
    [(False, {RAN_FULL_SUITE_KEY: True}), (True, {RAN_TEST_FILES_KEY: ["tests/test_widget.py"]})],
    ids=["complete_suite", "impacted_files"],
)
def test_a_full_mode_pass_reports_the_complete_suite_or_the_impacted_files_it_ran(
    tmp_path: Path, remote_ci_enabled: bool, expected: dict[str, Any]
) -> None:
    repo = _repo_with_impacted_test(tmp_path)

    assert _passed_verification(repo, remote_ci_enabled=remote_ci_enabled) == [expected]


def test_a_passing_documentation_scan_reports_the_scan_files(tmp_path: Path) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    (repo / SCAN_TEST).parent.mkdir(parents=True)
    (repo / SCAN_TEST).write_text("def test_scan():\n    assert True\n", encoding="utf-8")

    assert _passed_verification(repo, " M NOTES.md\0") == [{RAN_TEST_FILES_KEY: [SCAN_TEST]}]


@pytest.mark.parametrize(
    ("status_output", "test_returncode", "targeted"),
    [
        ("", 0, True),
        (CHANGED_STATUS, PYTEST_NO_TESTS_COLLECTED_EXIT, True),
        (" M NOTES.md\0", 0, False),
    ],
    ids=["empty_targeted_selection", "targeted_selection_collects_no_test", "documentation_without_scan_tests"],
)
def test_a_verification_that_ran_no_test_reports_no_entry(
    tmp_path: Path, status_output: str, test_returncode: int, targeted: bool
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=status_output, test_returncode=test_returncode)

    assert review_loop_verify._verify_tests(
        str(repo), 2, callbacks=_callbacks(runner), test_run=_targeted_run() if targeted else None
    ) == (True, True, None)

    assert drained(RESOLVER_PRE_PUSH_RUNS) == []


@pytest.mark.parametrize("path", ["targeted", "impacted", "full"])
def test_a_failing_verification_reports_no_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    monkeypatch.setattr(
        review_loop_verify, "resolver_test_verdict", lambda *_, **_selection: ResolverTestVerdict(False, "")
    )
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS, test_returncode=1, test_output=_failing_output(WIDGET_ID))

    _, tests_ok, _ = review_loop_verify._verify_tests(
        str(repo),
        2,
        callbacks=_callbacks(runner),
        remote_ci_enabled=path != "full",
        test_run=_targeted_run() if path == "targeted" else None,
    )

    assert tests_ok is False
    assert drained(RESOLVER_PRE_PUSH_RUNS) == []
