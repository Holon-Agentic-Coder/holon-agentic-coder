from __future__ import annotations

import itertools
import json
import subprocess
import threading
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.agent_runner import CONFLICT_RESOLVER_ROLE
from sandbox_executor.entrypoint import conflict_resolver_verify, executor_test_run, test_failure_classify
from sandbox_executor.entrypoint.executor_targeted_run import TargetedSelectionInputs, measure_targeted_executor_tests
from sandbox_executor.entrypoint.failed_test_names import failed_tests_of
from sandbox_executor.entrypoint.review_failure_detail import failed_test_ids
from sandbox_executor.entrypoint.test_failure_classify import ShortSummaryRunner
from sandbox_executor.entrypoint.test_failure_loop import measure_selection
from sandbox_executor.entrypoint.test_failure_record import recorded_failures
from sandbox_executor.entrypoint.test_measurement import TestMeasurement, run_in_process_group
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import FlowCheckpoint, load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.conflict_resolver_role import _record_verdict_tests
from sandbox_executor.flow.review import consolidated_verification, local_tests, streaming_dispatch
from sandbox_executor.flow.review.background_test_measurement import BackgroundSuite, BackgroundTestMeasurement
from sandbox_executor.flow.stages import child_parent_sync, codemod_executor
from sandbox_executor.flow.stages.child_parent_sync import _sync_and_retest_child
from sandbox_executor.flow.stages.children import _run_one_child
from sandbox_executor.flow.test_evidence import _recorded_test_fields, _test_results_package
from sandbox_executor.git import run_git
from sandbox_executor.last_test_run import (
    KIND_LOCAL,
    MAX_NAMED_FAILURES,
    NO_TEST_NAME_FOUND,
    SuiteRun,
    bounded_failed_tests,
    forget_test_runs,
    last_failed_tests,
    record_suite_run,
)
from sandbox_executor.resolver_result import read_container_resolver_result

from tests.flow.decomposition_fakes import decomposed_flow, push_commit
from tests.flow.helpers import BudgetRoleAgents, _budget_context
from tests.flow.stages import test_child_parent_sync as child_sync_tests
from tests.flow.stages.test_children import _decomposed_context, _resume_execute_stage
from tests.process_helpers import checked_git

ready = child_sync_tests.ready

FAILED_ID = "tests/test_app.py::test_adds"
ERRORED_ID = "tests/test_app.py::test_divides"
HALT_LINE = f"halted: failed tests: {FAILED_ID}, {ERRORED_ID}"
EXECUTION_BRANCH = "I-1-x/P-2-a-b/E-3-a-b/_"
PASSING_OUTPUT = "tests/test_app.py ...\n3 passed in 0.4s\n"


def pytest_output(*failed_ids: str, errored_ids: tuple[str, ...] = ()) -> str:
    summary = [f"FAILED {test_id} - AssertionError: assert 1 == 2" for test_id in failed_ids]
    summary += [f"[gw1] ERROR {test_id} - ZeroDivisionError" for test_id in errored_ids]
    counts = f"{len(failed_ids)} failed, {len(errored_ids)} error, 3 passed in 0.5s"
    return "\n".join(["tests/test_app.py F.E..", "=== short test summary info ===", *summary, f"=== {counts} ==="])


FAILING_OUTPUT = pytest_output(FAILED_ID, errored_ids=(ERRORED_ID,))
# why: more failures than the loop, the background run and the conflict resolver each keep names of.
MANY_IDS = tuple(f"tests/test_app.py::test_many_{number:03}" for number in range(120))
MANY_OUTPUT = pytest_output(*MANY_IDS)
NAMED_OUTPUTS = [(FAILING_OUTPUT, (FAILED_ID, ERRORED_ID), 0), (MANY_OUTPUT, MANY_IDS[:MAX_NAMED_FAILURES], 110)]


class FakeTestProcess:
    def __init__(self) -> None:
        self.outputs: list[tuple[int, str]] = []
        self.commands: list[list[str]] = []

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(list(argv))
        returncode, stdout = self.outputs.pop(0) if self.outputs else (1, FAILING_OUTPUT)
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")


@pytest.fixture(autouse=True)
def no_earlier_test_run() -> Iterator[None]:
    forget_test_runs()
    yield
    forget_test_runs()


@pytest.fixture
def test_process(monkeypatch: pytest.MonkeyPatch) -> FakeTestProcess:
    process = FakeTestProcess()
    monkeypatch.setattr(local_tests, "run_measurement", local_tests._measure_with_short_summary)
    monkeypatch.setattr(ShortSummaryRunner.__init__, "__defaults__", (process,))
    return process


@pytest.fixture
def app_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "app"
    (repo / "tests").mkdir(parents=True)
    (repo / "app.py").write_text("VALUE = 1\n")
    (repo / "tests" / "test_app.py").write_text("def test_adds():\n    assert True\n")
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "init")
    return repo


def record_halt(checkpoint_dir: Path, result: StageResult) -> dict[str, Any]:
    checkpoint_dir.mkdir(exist_ok=True)
    context = FlowContext(intent_data={"slug": "halt"}, token_reduce=False)
    engine = PipelineEngine(context, checkpoint_path=str(checkpoint_dir / "checkpoint.json"))
    engine._record_stage(result.stage, result)
    return {"logs": context.logs, "checkpoint": json.loads((checkpoint_dir / "checkpoint.json").read_text())}


def saved_payload(recorded: dict[str, Any], stage: FlowStage) -> dict[str, Any]:
    return recorded["checkpoint"]["context"]["stage_results"][stage.value]["payload"]


def assert_names_logged_and_saved(
    recorded: dict[str, Any], stage: FlowStage, names: tuple[str, ...] = (FAILED_ID, ERRORED_ID), omitted: int = 0
) -> None:
    more = f" (+{omitted} more)" if omitted else ""
    halt_line = f"Stage '{stage.value}' halted: failed tests: {', '.join(names)}{more}"
    assert any(line.endswith(halt_line) for line in recorded["logs"])
    assert saved_payload(recorded, stage)["failed_tests"] == {"names": list(names), "omitted": omitted}


def test_a_codemod_run_with_failing_tests_names_them_in_the_halt_log_and_checkpoint(tmp_path, app_repo, test_process):
    failure, measurement = codemod_executor._verification_measurement(str(app_repo), lambda *_: 0)

    assert failure is not None and measurement is not None
    recorded = record_halt(tmp_path, StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error=failure))
    assert_names_logged_and_saved(recorded, FlowStage.EXECUTE)
    assert test_process.commands == [["uv", "run", "task", "test"]]


def test_a_targeted_consolidated_tree_verification_names_the_failed_tests(
    tmp_path, app_repo, test_process, monkeypatch
):
    lint = subprocess.CompletedProcess(["uv", "run", "task", "lint"], 0, stdout="", stderr="")
    monkeypatch.setattr(consolidated_verification, "_runner", lambda *_args, **_kwargs: lint)
    context = FlowContext(repo_dir=str(app_repo), targeted_review_tests=True)
    verify = streaming_dispatch._consolidated_tree_verifier(context, [SimpleNamespace(path="tests/test_app.py")])

    verdict = verify(str(app_repo))

    assert verdict.tests_passed is False
    assert "tests/test_app.py" in test_process.commands[0]
    halt = StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, error="fixes not consolidated")
    assert_names_logged_and_saved(record_halt(tmp_path, halt), FlowStage.REVIEW)


def full_suite_runner(test_output: str, returncode: int = 1) -> Any:
    def runner(args: Any, cwd: str, env: Any) -> subprocess.CompletedProcess[str]:
        failing = list(args) == ["uv", "run", "task", "test"]
        stdout = test_output if failing else ""
        return subprocess.CompletedProcess(list(args), returncode if failing else 0, stdout=stdout, stderr="")

    return runner


def test_a_full_suite_consolidated_tree_verification_names_the_failed_tests(tmp_path, app_repo, monkeypatch):
    monkeypatch.setattr(consolidated_verification, "_runner", full_suite_runner(FAILING_OUTPUT))
    context = FlowContext(repo_dir=str(app_repo), targeted_review_tests=False)
    verify = streaming_dispatch._consolidated_tree_verifier(context, [SimpleNamespace(path="tests/test_app.py")])

    verdict = verify(str(app_repo))

    assert verdict.tests_passed is False and verdict.test_mode == "full"
    halt = StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, error="fixes not consolidated")
    assert_names_logged_and_saved(record_halt(tmp_path, halt), FlowStage.REVIEW)


def test_a_full_suite_verification_replaces_the_names_of_an_earlier_run(tmp_path, app_repo, monkeypatch):
    monkeypatch.setattr(consolidated_verification, "_runner", full_suite_runner(pytest_output(STAGE_3_ID)))
    assert consolidated_verification._verify_consolidated_tree(str(app_repo)).tests_passed is False
    monkeypatch.setattr(consolidated_verification, "_runner", full_suite_runner(PASSING_OUTPUT, returncode=0))

    assert consolidated_verification._verify_consolidated_tree(str(app_repo)).tests_passed is True
    halt = StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, error="fixes not consolidated")
    assert "failed_tests" not in saved_payload(record_halt(tmp_path, halt), FlowStage.REVIEW)

    monkeypatch.setattr(consolidated_verification, "_runner", full_suite_runner(FAILING_OUTPUT))
    consolidated_verification._verify_consolidated_tree(str(app_repo))
    assert_names_logged_and_saved(record_halt(tmp_path / "failing", halt), FlowStage.REVIEW)


@pytest.mark.parametrize(
    "output",
    [
        FAILING_OUTPUT,
        "Timeout: the test run was killed\n",
        pytest_output(*(f"tests/test_app.py::test_{'x' * 80}_{index}" for index in range(12))),
    ],
)
def test_the_full_suite_naming_matches_the_entrypoint_naming(output):
    measurement = TestMeasurement(0.5, 1, 1, 0, 1, None, "")

    assert bounded_failed_tests(failed_test_ids(output)) == failed_tests_of(measurement, output)


def test_the_stage_4_local_tests_name_the_failed_tests(tmp_path, app_repo, test_process, monkeypatch):
    monkeypatch.setattr(local_tests, "_review_failure_loop", lambda *_: None)
    context = FlowContext(repo_dir=str(app_repo), execution_branch=EXECUTION_BRANCH)
    stage_3 = {"test_pass_rate": 0.5, "tests_failed": 1, "head_sha": "stage3sha"}
    context.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=stage_3)

    rate, failed = local_tests._ReviewTestGate(context, str(app_repo)).evidence({"source": "local_tests"})

    assert (failed, rate) == (True, 0.6)
    halt = StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, error="local tests failed")
    assert_names_logged_and_saved(record_halt(tmp_path, halt), FlowStage.REVIEW)


def test_the_child_re_test_after_the_parent_sync_names_the_failed_tests(tmp_path, ready, test_process):
    with pytest.MonkeyPatch.context() as real_seam:
        real_seam.setattr(child_parent_sync, "run_synced_head_tests", None)
        gate = _sync_and_retest_child(ready.context, child_sync_tests.PAYLOAD, ready.entry)

    assert gate.error is not None and gate.error.endswith(f"; failed tests: {FAILED_ID}, {ERRORED_ID}")
    assert ready.entry["failed_tests"] == {"names": [FAILED_ID, ERRORED_ID], "omitted": 0}
    payload = {"decomposed": True, "children_progress": [dict(ready.entry)]}
    halt = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error=gate.error, payload=payload)
    forget_test_runs()
    assert_names_logged_and_saved(record_halt(tmp_path / "parent", halt), FlowStage.EXECUTE)


RAISING_RE_TESTS = [
    ("_create_worktree", [], None),
    ("_remove_worktree", [(0, PASSING_OUTPUT)], None),
    ("_remove_worktree", [(1, FAILING_OUTPUT)], {"names": [FAILED_ID, ERRORED_ID], "omitted": 0}),
]


@pytest.mark.parametrize(
    ("broken_step", "outputs", "named"),
    RAISING_RE_TESTS,
    ids=["no-test-started", "after-a-green-run", "after-a-failed-run"],
)
def test_a_child_re_test_that_raises_names_only_the_tests_its_run_failed(
    ready, test_process, broken_step, outputs, named
):
    def busy(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("busy")

    test_process.outputs += outputs
    with pytest.MonkeyPatch.context() as real_seam:
        real_seam.setattr(child_parent_sync, "run_synced_head_tests", None)
        real_seam.setattr(child_parent_sync, broken_step, busy)
        gate = _sync_and_retest_child(ready.context, child_sync_tests.PAYLOAD, ready.entry)

    assert len(test_process.commands) == len(outputs)
    assert gate.error is not None and "OSError: busy" in gate.error
    assert "parent_sync" not in ready.entry and ready.entry.get("failed_tests") == named
    payload = {"decomposed": True, "children_progress": [dict(ready.entry)]}
    halt = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error=gate.error, payload=payload)
    recorded = record_halt(ready.origin.parent / "parent", halt)
    if named:
        assert_names_logged_and_saved(recorded, FlowStage.EXECUTE)
    else:
        assert "failed_tests" not in saved_payload(recorded, FlowStage.EXECUTE)
        assert not any("halted: " in line for line in recorded["logs"])


def test_a_passing_child_re_test_drops_the_names_of_an_earlier_failing_one(ready, test_process):
    ready.entry["failed_tests"] = {"names": [FAILED_ID], "omitted": 0}
    test_process.outputs.append((0, PASSING_OUTPUT))
    with pytest.MonkeyPatch.context() as real_seam:
        real_seam.setattr(child_parent_sync, "run_synced_head_tests", None)
        gate = _sync_and_retest_child(ready.context, child_sync_tests.PAYLOAD, ready.entry)

    assert gate.error is None
    assert "failed_tests" not in ready.entry


def test_the_stage_3_executor_row_carries_the_names_into_the_execute_payload_and_checkpoint(tmp_path, test_process):
    repo = SimpleNamespace(run=lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=""))
    summary_row = executor_test_run.measure_executor_tests(str(tmp_path), repo, "success", failure_loop=lambda *_: None)
    payload = {"exit_code": 0, **_recorded_test_fields(summary_row)}
    halt = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="tests failed", payload=payload)

    recorded = record_halt(tmp_path, halt)

    assert saved_payload(recorded, FlowStage.EXECUTE)["test_failed_names"] == {
        "names": [FAILED_ID, ERRORED_ID],
        "omitted": 0,
    }
    assert_names_logged_and_saved(recorded, FlowStage.EXECUTE)


def test_a_failing_run_whose_output_names_no_test_says_so(tmp_path, app_repo, test_process):
    test_process.outputs.append((124, "Timeout: the test run was killed\n"))
    codemod_executor._verification_measurement(str(app_repo), lambda *_: 0)

    recorded = record_halt(tmp_path, StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="x"))

    assert any(f"Stage 'execute' halted: {NO_TEST_NAME_FOUND}" in line for line in recorded["logs"])
    assert saved_payload(recorded, FlowStage.EXECUTE)["failed_tests"]["no_test_name_found"] is True


def test_a_halt_after_green_tests_claims_no_names(tmp_path, app_repo, test_process):
    test_process.outputs += [(1, FAILING_OUTPUT), (0, PASSING_OUTPUT)]
    codemod_executor._verification_measurement(str(app_repo), lambda *_: 0)
    codemod_executor._verification_measurement(str(app_repo), lambda *_: 0)

    recorded = record_halt(tmp_path, StageResult(stage=FlowStage.PLAN, status=StageStatus.FAILED, error="no plan"))

    assert "failed_tests" not in saved_payload(recorded, FlowStage.PLAN)
    assert not any("failed tests" in line for line in recorded["logs"])


def test_naming_the_failed_tests_changes_no_status_error_or_halt(tmp_path, app_repo, test_process):
    unnamed = record_halt(tmp_path / "unnamed", _halted_review())
    codemod_executor._verification_measurement(str(app_repo), lambda *_: 0)
    named = record_halt(tmp_path / "named", _halted_review())

    def verdict(recorded: dict[str, Any]) -> tuple[Any, ...]:
        saved = recorded["checkpoint"]["context"]["stage_results"]["review"]
        return saved["status"], saved["error"], saved["payload"].get("verdict")

    assert verdict(named) == verdict(unnamed) == ("halted_for_human", "consensus not reached", "REJECTED")
    assert "failed_tests" in saved_payload(named, FlowStage.REVIEW)


def _halted_review() -> StageResult:
    payload = {"verdict": "REJECTED"}
    return StageResult(FlowStage.REVIEW, StageStatus.HALTED_FOR_HUMAN, error="consensus not reached", payload=payload)


def test_a_pipeline_run_starts_with_no_test_run_of_an_earlier_run(tmp_path, test_process, app_repo, monkeypatch):
    monkeypatch.chdir(tmp_path)
    codemod_executor._verification_measurement(str(app_repo), lambda *_: 0)
    assert last_failed_tests() is not None
    context = FlowContext(repo_dir=str(tmp_path), target_worktree=str(tmp_path), intent_branch=None, token_reduce=False)

    PipelineEngine(context, checkpoint_path=str(tmp_path / "checkpoint.json")).run()

    assert last_failed_tests() is None


def test_a_checkpoint_written_before_the_names_existed_loads_as_it_did(tmp_path):
    row = {"test_pass_rate": 0.5, "tests_failed": 1, "tests_passed": 1, "test_exit_code": 1}
    result = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload=_recorded_test_fields(row))
    recorded = record_halt(tmp_path, result)

    restored = load_checkpoint(tmp_path / "checkpoint.json").context.stage_results["execute"]

    assert "failed_tests" not in restored.payload and "test_failed_names" not in restored.payload
    assert restored.payload == saved_payload(recorded, FlowStage.EXECUTE)
    assert "failed_names" not in _test_results_package(restored.payload, 0.5, 1)


STAGE_3_ID = "tests/test_app.py::test_stage_3"


def _review_halt_carrying_stage_3_names() -> StageResult:
    package = {"passed": False, "failed_names": {"names": [STAGE_3_ID], "omitted": 0}}
    return StageResult(FlowStage.REVIEW, StageStatus.HALTED_FOR_HUMAN, error="x", payload={"test_results": package})


def test_a_review_halt_names_the_stage_4_failures_over_the_stage_3_package(tmp_path, app_repo, test_process):
    codemod_executor._verification_measurement(str(app_repo), lambda *_: 0)

    recorded = record_halt(tmp_path, _review_halt_carrying_stage_3_names())

    assert_names_logged_and_saved(recorded, FlowStage.REVIEW)


def test_a_review_halt_after_green_stage_4_tests_claims_no_stage_3_names(tmp_path, app_repo, test_process):
    test_process.outputs.append((0, PASSING_OUTPUT))
    codemod_executor._verification_measurement(str(app_repo), lambda *_: 0)

    recorded = record_halt(tmp_path, _review_halt_carrying_stage_3_names())

    assert "failed_tests" not in saved_payload(recorded, FlowStage.REVIEW)


def test_a_review_halt_without_a_stage_4_run_names_the_stage_3_package(tmp_path):
    recorded = record_halt(tmp_path, _review_halt_carrying_stage_3_names())

    assert saved_payload(recorded, FlowStage.REVIEW)["failed_tests"] == {"names": [STAGE_3_ID], "omitted": 0}


def test_a_halt_of_a_stage_that_ran_no_tests_claims_no_names_of_an_earlier_stage(
    tmp_path, app_repo, test_process, monkeypatch
):
    codemod_executor._verification_measurement(str(app_repo), lambda *_: 0)
    context = FlowContext(intent_data={"slug": "halt"}, token_reduce=False)
    engine = PipelineEngine(context, checkpoint_path=str(tmp_path / "checkpoint.json"))
    monkeypatch.setattr(engine, "timed_execute_stage", lambda _stage: _halted_review())

    engine._record_stage(FlowStage.REVIEW, engine._run_stage_once(FlowStage.REVIEW))

    assert "failed_tests" not in context.stage_results["review"].payload
    assert not any("failed tests" in line for line in context.logs)


def test_a_targeted_selection_that_selects_no_test_is_not_recorded_as_a_failing_run(tmp_path, app_repo, test_process):
    measurement, _output = measure_selection(str(app_repo), targeted=(["README.md"], []))

    assert measurement.rate is None and test_process.commands == []
    recorded = record_halt(tmp_path, StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED, error="merge"))
    assert "failed_tests" not in saved_payload(recorded, FlowStage.REVIEW)
    assert not any("failed tests" in line or NO_TEST_NAME_FOUND in line for line in recorded["logs"])


def test_a_passing_verification_of_another_tree_keeps_the_names_of_a_failing_local_run(
    tmp_path, app_repo, test_process, monkeypatch
):
    codemod_executor._verification_measurement(str(app_repo), lambda *_: 0)
    monkeypatch.setattr(consolidated_verification, "_runner", full_suite_runner(PASSING_OUTPUT, returncode=0))
    consolidated_tree = tmp_path / "consolidated"
    consolidated_tree.mkdir()

    assert consolidated_verification._verify_consolidated_tree(str(consolidated_tree)).tests_passed is True
    halt = StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, error="local tests failed")
    assert_names_logged_and_saved(record_halt(tmp_path / "halt", halt), FlowStage.REVIEW)


FIRST_HALT_ID = "tests/test_app.py::test_first_halt"
SECOND_HALT_ID = "tests/test_app.py::test_second_halt"


@pytest.fixture
def saved_stage_results(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    saved: list[str] = []
    save = FlowCheckpoint.save

    def save_and_capture(checkpoint: FlowCheckpoint, *args: Any, **kwargs: Any) -> Path:
        path = save(checkpoint, *args, **kwargs)
        saved.append(json.dumps(json.loads(Path(path).read_text(encoding="utf-8"))["context"]["stage_results"]))
        return path

    monkeypatch.setattr(FlowCheckpoint, "save", save_and_capture)
    return saved


def halt_the_second_child_re_test_on(test_process: FakeTestProcess, failed_id: str) -> None:
    test_process.outputs += [(0, PASSING_OUTPUT), (1, pytest_output(failed_id))]


def test_a_resume_that_halts_again_records_and_logs_only_the_names_of_this_halt(
    flow_repos, tmp_path, test_process, saved_stage_results
):
    host, origin = flow_repos
    ctx, agents = _decomposed_context(host, origin, tmp_path)
    halt_the_second_child_re_test_on(test_process, FIRST_HALT_ID)

    with decomposed_flow(origin, tmp_path) as _reviews, pytest.MonkeyPatch.context() as real_seam:
        real_seam.setattr(child_parent_sync, "run_synced_head_tests", None)
        halted = PipelineEngine(ctx).run()["execute"]
        test_process.outputs.append((1, pytest_output(SECOND_HALT_ID)))
        saves_before_resume = len(saved_stage_results)
        resumed = _resume_execute_stage(host, agents)

    assert halted.payload["failed_tests"] == {"names": [FIRST_HALT_ID], "omitted": 0}
    restored = load_checkpoint(get_default_checkpoint_path(str(host), "budget-test")).context
    execute = restored.stage_results["execute"]
    assert resumed.status == execute.status == StageStatus.FAILED
    assert execute.payload["failed_tests"] == {"names": [SECOND_HALT_ID], "omitted": 0}
    assert execute.payload["children_progress"][1]["failed_tests"] == {"names": [SECOND_HALT_ID], "omitted": 0}
    assert not any(FIRST_HALT_ID in saved for saved in saved_stage_results[saves_before_resume:])
    assert any(f"Stage 'execute' halted: failed tests: {SECOND_HALT_ID}" in line for line in restored.logs)


@pytest.mark.parametrize("resume_outcome", ["merge-refused", "passes"])
def test_a_resume_that_does_not_halt_on_tests_leaves_no_earlier_names_in_any_checkpoint(
    flow_repos, tmp_path, test_process, saved_stage_results, resume_outcome
):
    host, origin = flow_repos
    ctx, agents = _decomposed_context(host, origin, tmp_path)
    halt_the_second_child_re_test_on(test_process, FIRST_HALT_ID)

    with decomposed_flow(origin, tmp_path) as reviews, pytest.MonkeyPatch.context() as real_seam:
        real_seam.setattr(child_parent_sync, "run_synced_head_tests", None)
        halted = PipelineEngine(ctx).run()["execute"]
        test_process.outputs.append((0, PASSING_OUTPUT))
        reviews.gh.checks_bucket = "fail" if resume_outcome == "merge-refused" else "pass"
        saves_before_resume = len(saved_stage_results)
        resumed = _resume_execute_stage(host, agents)

    assert halted.payload["failed_tests"] == {"names": [FIRST_HALT_ID], "omitted": 0}
    expected_status = StageStatus.FAILED if resume_outcome == "merge-refused" else StageStatus.SUCCESS
    assert resumed.status == expected_status, resumed.error
    assert len(saved_stage_results) > saves_before_resume
    assert not any(FIRST_HALT_ID in saved for saved in saved_stage_results[saves_before_resume:])
    restored = load_checkpoint(get_default_checkpoint_path(str(host), "budget-test")).context
    assert "failed_tests" not in restored.stage_results["execute"].payload
    assert not any("failed_tests" in entry for entry in restored.stage_results["execute"].payload["children_progress"])


def test_a_child_flow_halted_by_failing_tests_gives_their_names_to_the_parent_checkpoint(
    flow_repos, tmp_path, test_process
):
    host, origin = flow_repos
    ctx, _agents = _decomposed_context(host, origin, tmp_path)
    test_process.outputs.append((1, pytest_output(FIRST_HALT_ID)))
    child_review_tree = tmp_path / "child-review"
    child_review_tree.mkdir()

    def run_the_child_review_tests(child: FlowContext, _number: int) -> None:
        if child.intent_data.get("slug") == child_sync_tests.SECOND:
            measure_selection(str(child_review_tree))

    with decomposed_flow(origin, tmp_path, fail_once_for=child_sync_tests.SECOND) as reviews:
        reviews.while_reviewing = run_the_child_review_tests
        halted = PipelineEngine(ctx).run()["execute"]

    expected = {"names": [FIRST_HALT_ID], "omitted": 0}
    restored = load_checkpoint(get_default_checkpoint_path(str(host), "budget-test")).context
    execute = restored.stage_results["execute"]
    assert halted.status == execute.status == StageStatus.FAILED
    assert execute.payload["children_progress"][1]["failed_tests"] == expected
    assert execute.payload["failed_tests"] == expected
    assert any(f"Stage 'execute' halted: failed tests: {FIRST_HALT_ID}" in line for line in restored.logs)
    assert test_process.commands == [["uv", "run", "task", "test"]]


def test_a_parent_halt_after_a_child_run_claims_no_names_of_the_child_tests(tmp_path, monkeypatch):
    stages = "sandbox_executor.flow.stages.children"
    child = FlowContext(intent_data={"slug": "child"}, token_reduce=False)
    monkeypatch.setattr(f"{stages}._build_child_intent", lambda *_args: {"slug": "child"})
    monkeypatch.setattr(f"{stages}._child_context", lambda *_args: child)
    monkeypatch.setattr(f"{stages}._fetch_refspecs_error", lambda *_args: None)

    def run_child_with_failing_tests(_child: FlowContext, _from_stage: FlowStage | None) -> dict[str, StageResult]:
        record_suite_run(SuiteRun(KIND_LOCAL, "child commit", "child base", False, (FAILED_ID,)))
        return {}

    entry = {"index": 1, "slug": "child", "intent_branch": "I-1-parent--child/_"}
    payload = {"plan_branch": "P/_", "children_progress": [entry]}
    parent = FlowContext(intent_data={"slug": "parent"}, token_reduce=False)
    _run_one_child(parent, payload, entry, resume=False, run_child=run_child_with_failing_tests)
    merge_refusal = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload=payload, error="refused")

    recorded = record_halt(tmp_path / "parent", merge_refusal)

    assert "failed_tests" not in saved_payload(recorded, FlowStage.EXECUTE)
    assert not any("failed tests" in line for line in recorded["logs"])


@pytest.fixture
def git_checkout(app_repo: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setattr(local_tests, "run_git", run_git)
    checked_git(app_repo, "checkout", "-q", "-b", EXECUTION_BRANCH)
    (app_repo / "app.py").write_text("VALUE = 2\n")
    checked_git(app_repo, "commit", "-q", "-am", "execute")

    return SimpleNamespace(
        path=str(app_repo),
        head=checked_git(app_repo, "rev-parse", "HEAD"),
        run=lambda args, check=False: subprocess.run(
            ["git", *args], cwd=app_repo, capture_output=True, text=True, check=check
        ),
    )


@pytest.fixture
def every_test_process(test_process: FakeTestProcess, monkeypatch: pytest.MonkeyPatch) -> FakeTestProcess:
    monkeypatch.setattr(test_failure_classify, "run_in_process_group", test_process)
    monkeypatch.setattr(test_failure_classify.BaseSnapshot.__init__, "__defaults__", (test_process,))
    return test_process


def test_a_failing_targeted_stage_3_run_names_its_tests_at_an_execute_halt_and_at_a_review_halt(
    tmp_path, git_checkout, every_test_process
):
    every_test_process.outputs += [*[(1, FAILING_OUTPUT)] * 3, (0, PASSING_OUTPUT)]
    inputs = TargetedSelectionInputs("## Touch Set\n\n- `tests/test_app.py`\n")
    row = measure_targeted_executor_tests(git_checkout.path, git_checkout, "success", inputs=inputs)
    payload = {"exit_code": 0, "head_sha": git_checkout.head, **_recorded_test_fields(row)}
    executed = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="tests failed", payload=payload)

    assert (row["test_mode"], row["test_failure_classification"]) == ("targeted", "introduced")
    assert "tests/test_app.py" in every_test_process.commands[0]
    assert_names_logged_and_saved(record_halt(tmp_path / "execute", executed), FlowStage.EXECUTE)

    forget_test_runs()
    context = FlowContext(
        repo_dir=git_checkout.path, execution_branch=EXECUTION_BRANCH, targeted_review_tests=True, token_reduce=False
    )
    context.stage_results["execute"] = StageResult(FlowStage.EXECUTE, StageStatus.SUCCESS, payload=payload)
    commands_before_review = len(every_test_process.commands)
    ci_status = {"source": "local_tests"}

    rate, failed = local_tests._ReviewTestGate(context, git_checkout.path).evidence(ci_status)

    assert (rate, failed, ci_status["test_source"]) == (0.6, True, "stage_3")
    assert len(every_test_process.commands) == commands_before_review
    halt = StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, error="tests failed")
    assert_names_logged_and_saved(record_halt(tmp_path / "review", halt), FlowStage.REVIEW)


FLAKY_FIRST_RUN = [(1, pytest_output(FAILED_ID)), *[(0, PASSING_OUTPUT)] * 3]


@pytest.mark.parametrize(
    ("outputs", "classification"),
    [([*[(1, MANY_OUTPUT)] * 3, (0, PASSING_OUTPUT)], "introduced"), ([*FLAKY_FIRST_RUN, (1, MANY_OUTPUT)], "flaky")],
    ids=["first-run", "re-run-of-the-selection"],
)
def test_a_stage_3_run_with_more_failures_than_the_loop_keeps_counts_every_test_left_out(
    tmp_path, git_checkout, every_test_process, outputs, classification
):
    every_test_process.outputs += [*outputs, *[(0, PASSING_OUTPUT)] * 3]
    inputs = TargetedSelectionInputs("## Touch Set\n\n- `tests/test_app.py`\n")

    row = measure_targeted_executor_tests(git_checkout.path, git_checkout, "success", inputs=inputs)

    assert (row["test_failure_status"], row["test_failure_classification"]) == ("blocked", classification)
    payload = {"exit_code": 0, "head_sha": git_checkout.head, **_recorded_test_fields(row)}
    halt = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="tests failed", payload=payload)
    recorded = record_halt(tmp_path / "execute", halt)
    assert_names_logged_and_saved(recorded, FlowStage.EXECUTE, MANY_IDS[:MAX_NAMED_FAILURES], 110)


def test_a_failing_impacted_precheck_names_the_failed_tests(tmp_path, app_repo, test_process):
    measurement = executor_test_run.run_impacted_precheck(
        str(app_repo), ["tests/test_app.py"], session=lambda *args: test_process(*args)
    )

    assert measurement is not None and measurement.mode == "targeted"
    payload = {"exit_code": 0, **_recorded_test_fields(executor_test_run.measurement_fields(measurement))}
    halt = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="tests failed", payload=payload)
    recorded = record_halt(tmp_path, halt)
    assert saved_payload(recorded, FlowStage.EXECUTE)["test_failed_names"]["names"] == [FAILED_ID, ERRORED_ID]
    assert_names_logged_and_saved(recorded, FlowStage.EXECUTE)


@pytest.mark.parametrize("named_output", NAMED_OUTPUTS, ids=["few", "many"])
def test_a_background_run_taken_over_by_the_review_names_the_failed_tests(
    tmp_path, git_checkout, monkeypatch, named_output
):
    output, names, omitted = named_output
    monkeypatch.setattr(local_tests, "_review_failure_loop", lambda *_: None)
    measured = TestMeasurement(0.6, 3, 1, 1, 1, None, "", seconds=5.0)
    failing = local_tests._MeasurementWithOutput(**vars(measured), full_output=output)
    suite = BackgroundSuite(
        lambda _checkout, **_kwargs: failing,
        ShortSummaryRunner,
        TestMeasurement,
        60.0,
        run_in_process_group,
        recorded_failures,
    )
    background = BackgroundTestMeasurement(git_checkout.head, suite, git_checkout.path)
    background.start()
    review_tests = local_tests._ReviewLocalTests(git_checkout.path)
    review_tests.background = background

    try:
        assert review_tests.measure().failed is True
    finally:
        background.close()
    halt = StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, error="tests failed")
    assert_names_logged_and_saved(record_halt(tmp_path, halt), FlowStage.REVIEW, names, omitted)


@pytest.mark.parametrize("named_output", NAMED_OUTPUTS, ids=["few", "many"])
@pytest.mark.parametrize("targeted_paths", [None, ["tests/test_app.py"]])
def test_a_failing_merge_resolution_names_the_failed_tests(
    tmp_path, git_checkout, monkeypatch, targeted_paths, named_output
):
    output, names, omitted = named_output
    real_run = conflict_resolver_verify.run_cmd

    def run_cmd(args: list[str], **kwargs: Any) -> Any:
        if args[0] != "uv":
            return real_run(args, **kwargs)
        lints = args[-1] == "lint"
        return subprocess.CompletedProcess(args, 0 if lints else 1, stdout="" if lints else output, stderr="")

    monkeypatch.setattr(conflict_resolver_verify, "run_cmd", run_cmd)
    monkeypatch.setattr(conflict_resolver_verify, "check_lockfile", lambda _repo: "")
    monkeypatch.setattr(conflict_resolver_verify, "read_decision", lambda _path: None)
    verdict = conflict_resolver_verify.verify_resolution(git_checkout.path, "decision.md", targeted_paths)
    forget_test_runs()

    _record_verdict_tests(json.loads(json.dumps(vars(verdict))), git_checkout.head)

    assert verdict.verdict == "tests_failed"
    halt = StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED, error="merge conflict not resolved")
    assert_names_logged_and_saved(record_halt(tmp_path, halt), FlowStage.REVIEW, names, omitted)


@pytest.mark.parametrize("conflict_tests_ran", [True, False])
def test_a_re_plan_halted_by_its_target_sync_names_only_the_tests_of_that_sync(
    flow_repos, tmp_path, test_process, conflict_tests_ran
):
    host, origin = flow_repos
    agents = BudgetRoleAgents(tmp_path, origin, plans=[(2.0, "")])
    ctx = _budget_context(host, agents, 10.0)
    test_process.outputs.append((1, pytest_output(FIRST_HALT_ID)))
    failing = {"verdict": "tests_failed", "test_exit": 1, "failing_tests": failed_test_ids(FAILING_OUTPUT)}
    verdict = failing if conflict_tests_ran else {"verdict": "lint_failed"}

    def dispatch(role: str, runner: str, model: str, args: list[str], **kwargs: Any) -> int:
        if role == CONFLICT_RESOLVER_ROLE:
            Path(kwargs["result_file"]).write_text(json.dumps(verdict), encoding="utf-8")
            return 0
        exit_code = agents(role, runner, model, args, **kwargs)
        if role == "executor":
            work = Path(kwargs["target_worktree"])
            (work / "src" / "outside.py").write_text("OUTSIDE = 1\n", encoding="utf-8")
            checked_git(work, "add", "-A")
            checked_git(work, "commit", "-q", "-m", "change a file outside the touch set")
            push_commit(origin, "main", {"src/shared.py": "TARGET = 1\n"})
            push_commit(origin, str(ctx.intent_branch), {"src/shared.py": "FLOW = 1\n"})
            checked_git(host, "fetch", "-q", "origin")
            measure_selection(str(tmp_path))
        return exit_code

    ctx.dispatcher = dispatch
    results = PipelineEngine(ctx).run()

    restored = load_checkpoint(get_default_checkpoint_path(str(host), "budget-test")).context
    plan = restored.stage_results["plan"]
    assert results["plan"].status == plan.status == StageStatus.FAILED
    assert plan.payload["sync_boundary"] == "turn" and plan.payload["conflicted_paths"] == ["src/shared.py"]
    assert restored.stage_results["execute"].payload["failed_tests"]["names"] == [FIRST_HALT_ID]
    halt_lines = [line for line in restored.logs if "Stage 'plan' halted: " in line]
    if conflict_tests_ran:
        assert plan.payload["failed_tests"] == {"names": [FAILED_ID, ERRORED_ID], "omitted": 0}
        assert len(halt_lines) == 1 and halt_lines[0].endswith(HALT_LINE)
    else:
        assert "failed_tests" not in plan.payload and halt_lines == []


def test_two_parallel_resolver_passes_with_nothing_applied_are_both_named(tmp_path, git_checkout):
    both_started = threading.Barrier(2)

    def failing_pass(failed_id: str) -> None:
        reported = {"dispositions": [], "lint_passed": True, "tests_passed": False, "failed_tests": [failed_id]}
        both_started.wait(timeout=10)
        result = read_container_resolver_result(
            {"resolver": True, "test_mode": "targeted", "test_seconds": 2.0, **reported}, 0, git_checkout.head
        )
        assert result.tests_passed is False and result.head_sha == git_checkout.head

    with ThreadPoolExecutor(max_workers=2) as passes:
        list(passes.map(failing_pass, (FAILED_ID, ERRORED_ID)))

    halt = StageResult(stage=FlowStage.REVIEW, status=StageStatus.HALTED_FOR_HUMAN, error="no fix was applied")
    recorded = record_halt(tmp_path, halt)
    saved = saved_payload(recorded, FlowStage.REVIEW)["failed_tests"]
    assert (sorted(saved["names"]), saved["omitted"]) == (sorted((FAILED_ID, ERRORED_ID)), 0)
    [halt_line] = [line for line in recorded["logs"] if "Stage 'review' halted: failed tests: " in line]
    assert FAILED_ID in halt_line and ERRORED_ID in halt_line


def test_a_later_halt_in_another_child_names_only_the_tests_of_that_child(flow_repos, tmp_path, test_process):
    host, origin = flow_repos
    ctx, agents = _decomposed_context(host, origin, tmp_path)
    test_process.outputs.append((1, pytest_output(FIRST_HALT_ID)))

    with decomposed_flow(origin, tmp_path) as _reviews, pytest.MonkeyPatch.context() as real_seam:
        real_seam.setattr(child_parent_sync, "run_synced_head_tests", None)
        first = PipelineEngine(ctx).run()["execute"]
        halt_the_second_child_re_test_on(test_process, SECOND_HALT_ID)
        second = _resume_execute_stage(host, agents)

    assert first.payload["failed_tests"] == {"names": [FIRST_HALT_ID], "omitted": 0}
    restored = load_checkpoint(get_default_checkpoint_path(str(host), "budget-test")).context
    execute = restored.stage_results["execute"]
    assert second.status == execute.status == StageStatus.FAILED
    assert execute.payload["failed_tests"] == {"names": [SECOND_HALT_ID], "omitted": 0}
    assert [entry.get("failed_tests") for entry in execute.payload["children_progress"]] == [
        None,
        {"names": [SECOND_HALT_ID], "omitted": 0},
    ]
    assert any(f"Stage 'execute' halted: failed tests: {SECOND_HALT_ID}" in line for line in restored.logs)


def without_failed_names(value: Any) -> Any:
    if isinstance(value, dict):
        added = ("failed_tests", "test_failed_names", "failed_names")
        return {key: without_failed_names(item) for key, item in value.items() if key not in added}
    return [without_failed_names(item) for item in value] if isinstance(value, list) else value


@pytest.mark.parametrize("resume_passes", [False, True])
def test_a_resume_from_a_checkpoint_without_the_names_says_so_or_leaves_none(
    flow_repos, tmp_path, test_process, monkeypatch, resume_passes
):
    host, origin = flow_repos
    monkeypatch.setattr(local_tests, "run_git", run_git)
    review_tree = tmp_path / "review-tree"

    def review_on_the_test_evidence(context: FlowContext) -> StageResult:
        if not review_tree.exists():
            checked_git(tmp_path, "clone", "-q", "-b", context.execution_branch, str(origin), str(review_tree))
        gate = local_tests._ReviewTestGate(context, str(review_tree))
        if gate.evidence({"source": "local_tests"})[1]:
            return StageResult(FlowStage.REVIEW, StageStatus.HALTED_FOR_HUMAN, error="tests failed")
        return StageResult(FlowStage.REVIEW, StageStatus.SUCCESS)

    monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", review_on_the_test_evidence)
    agents = BudgetRoleAgents(tmp_path, origin, plans=[(2.0, "")])
    agents.recorded_test_pass_rate = 0.5
    PipelineEngine(_budget_context(host, agents, 99.0)).run()
    checkpoint_path = Path(get_default_checkpoint_path(str(host), "budget-test"))
    earlier = without_failed_names(json.loads(checkpoint_path.read_text()))
    earlier["context"]["logs"] = []
    checkpoint_path.write_text(json.dumps(earlier))
    if resume_passes:
        (review_tree / "fix.py").write_text("FIXED = True\n")
        checked_git(review_tree, "add", "fix.py")
        checked_git(review_tree, "commit", "-q", "-m", "fix")
        test_process.outputs.append((0, PASSING_OUTPUT))

    checkpoint = load_checkpoint(checkpoint_path)
    checkpoint.context.dispatcher = agents
    resumed = PipelineEngine(checkpoint.context, from_stage=FlowStage.REVIEW).run()["review"]

    restored = load_checkpoint(checkpoint_path).context
    saved = restored.stage_results["review"]
    halt_lines = [line for line in restored.logs if "Stage 'review' halted: " in line]
    if resume_passes:
        assert resumed.status == saved.status == StageStatus.SUCCESS
        assert "failed_tests" not in saved.payload and halt_lines == []
        assert test_process.commands == [["uv", "run", "task", "test"]]
    else:
        assert resumed.status == saved.status == StageStatus.HALTED_FOR_HUMAN
        assert saved.payload["failed_tests"] == {"names": [], "omitted": 0, "no_test_name_found": True}
        assert len(halt_lines) == 1 and halt_lines[0].endswith(NO_TEST_NAME_FOUND)
        assert test_process.commands == []


@pytest.mark.parametrize("resume", list(itertools.product([FlowStage.EXECUTE, FlowStage.REVIEW], [False, True])))
def test_a_resume_from_execute_leaves_no_names_of_the_earlier_halt_in_any_checkpoint(
    flow_repos, test_process, monkeypatch, saved_stage_results, resume
):
    halted_stage, resume_passes = resume
    host, origin = flow_repos
    tmp_path = host.parent
    agents = BudgetRoleAgents(tmp_path, origin, plans=[(2.0, "")])
    halting_stages = {halted_stage}

    def dispatch(role: str, runner: str, model: str, args: list[str], **kwargs: Any) -> int:
        if role != "executor" or FlowStage.EXECUTE not in halting_stages:
            return agents(role, runner, model, args, **kwargs)
        measure_selection(str(tmp_path))
        return 1

    def review(_context: FlowContext) -> StageResult:
        if FlowStage.REVIEW not in halting_stages:
            return StageResult(FlowStage.REVIEW, StageStatus.SUCCESS)
        measure_selection(str(tmp_path))
        return StageResult(FlowStage.REVIEW, StageStatus.HALTED_FOR_HUMAN, error="tests failed")

    monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", review)
    test_process.outputs.append((1, pytest_output(FIRST_HALT_ID)))
    ctx = _budget_context(host, agents, 99.0)
    ctx.dispatcher = dispatch
    ctx.skip_calibrate = True
    PipelineEngine(ctx).run()
    checkpoint = load_checkpoint(get_default_checkpoint_path(str(host), "budget-test"))
    halted = checkpoint.context.stage_results[halted_stage.value]
    assert halted.payload["failed_tests"] == {"names": [FIRST_HALT_ID], "omitted": 0}

    halting_stages.clear()
    if not resume_passes:
        # why: a halt that ran no test ends the resume at Execute, so the earlier review result stays in the checkpoint.
        unchanged = StageResult(FlowStage.EXECUTE, StageStatus.FAILED, error="the executor changed nothing")
        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_execute_stage", lambda *_args, **_kwargs: unchanged)
    saves_before_resume = len(saved_stage_results)
    checkpoint.context.dispatcher = dispatch
    resumed = PipelineEngine(checkpoint.context, from_stage=FlowStage.EXECUTE).run()

    expected = StageStatus.SUCCESS if resume_passes else StageStatus.FAILED
    assert resumed["execute"].status == expected, resumed["execute"].error
    saved_during_resume = saved_stage_results[saves_before_resume:]
    assert saved_during_resume
    assert not any('"failed_tests"' in saved or FIRST_HALT_ID in saved for saved in saved_during_resume)
