from __future__ import annotations

import argparse
import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import resolver_test_failure, review_loop, review_loop_verify
from sandbox_executor.entrypoint.resolver_test_failure import ResolverTestVerdict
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
from sandbox_executor.entrypoint.test_failure_classify import FailureClass, RerunResult
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS, drained
from sandbox_executor.resolver_result import RESOLVER_TEST_RUN_KEYS, TEST_RUNS_KEY, read_container_resolver_result
from sandbox_executor.test_slots import SLOT_DIR_NAME


@pytest.fixture(autouse=True)
def _no_leaked_pre_push_runs() -> Iterator[None]:
    RESOLVER_PRE_PUSH_RUNS.clear()
    yield
    RESOLVER_PRE_PUSH_RUNS.clear()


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
        lambda _repo, _result: ResolverTestVerdict(False, "failure is pre-existing on the base"),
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
    ("classification", "pre_existing", "serial_reruns"),
    [
        (FailureClass.PRE_EXISTING.value, True, []),
        (FailureClass.FLAKY.value, False, [(WIDGET_TEST_ID,)]),
    ],
)
def test_cleared_failure_reports_the_failure_loop_selection_reruns_outside_the_pre_push_seconds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    classification: str,
    pre_existing: bool,
    serial_reruns: list[tuple[str, ...]],
) -> None:
    repo = _repo_with_impacted_test(tmp_path)
    runner = _RecordingRunCmd(status_output=CHANGED_STATUS, test_returncode=1, test_output=FAILING_OUTPUT)
    rerun_seconds = 40.0
    measurement = TestMeasurement(0.0, 0, 1, 0, 1, None, "", mode=TEST_MODE_TARGETED, seconds=rerun_seconds)
    selection_rerun = {"source": "selection_rerun", "test_mode": TEST_MODE_TARGETED, "test_seconds": rerun_seconds}
    blocked = LoopOutcome(
        "blocked", measurement, classification, failing_ids=(WIDGET_TEST_ID,), test_runs=[selection_rerun]
    )
    loop = SimpleNamespace(ports=SimpleNamespace(base_rerun=None), run=lambda _first, _output: blocked)
    serial_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", lambda _repo_dir, **_selection: loop)
    monkeypatch.setattr(resolver_test_failure, "pre_existing_untouched", lambda *_args: pre_existing)
    monkeypatch.setattr(
        resolver_test_failure,
        "resolver_serial_rerun",
        lambda _repo_dir, ids: serial_calls.append(ids) or RerunResult(passed=True, seconds=3.0),
    )
    tests = _targeted_run()

    outcome = review_loop_verify._verify_tests(str(repo), 1, callbacks=_callbacks(runner), test_run=tests)

    assert outcome == (True, True, None)
    assert serial_calls == serial_reruns
    assert tests.outcome_fields()["test_seconds"] < rerun_seconds
    expected_runs = (
        [
            selection_rerun,
            {
                "source": "serial_rerun",
                "test_mode": TEST_MODE_TARGETED,
                "test_seconds": 3.0,
                "cleared_failures": [WIDGET_TEST_ID],
            },
        ]
        if serial_reruns
        else [{**selection_rerun, "cleared_failures": [WIDGET_TEST_ID]}]
    )
    assert drained(RESOLVER_PRE_PUSH_RUNS) == expected_runs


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
