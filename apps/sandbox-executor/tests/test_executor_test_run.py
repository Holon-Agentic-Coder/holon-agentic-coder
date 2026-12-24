import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint import executor_test_run
from sandbox_executor.entrypoint.executor_test_run import measure_executor_tests, measurement_fields
from sandbox_executor.entrypoint.test_failure_classify import Diagnosis, FailureClass, RerunResult
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome
from sandbox_executor.entrypoint.test_measurement import TEST_TIMEOUT_ENV, run_test_task

from tests.process_helpers import ProcessResult, checked_git

PEAK_KEYS = {"test_peak_memory_fraction", "test_peak_memory_over_budget"}


class _FakeRepo:
    def __init__(self, stdout: str = "") -> None:
        self.run = lambda *_args, **_kwargs: ProcessResult(stdout=stdout)


def _fake(monkeypatch, stdout: str, returncode: int, raises: BaseException | None = None) -> None:
    def fake(workspace, runner=None, timeout=None):
        def run(argv, cwd, limit):
            if raises:
                raise raises
            return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

        return run_test_task(workspace, run, timeout=1)

    monkeypatch.setattr(executor_test_run, "run_test_task", fake)


@pytest.fixture(autouse=True)
def unread_cgroup_peak(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor_test_run, "peak_memory_fraction", lambda: None)
    monkeypatch.delenv(TEST_TIMEOUT_ENV, raising=False)


class _Clock:
    def __init__(self, *readings: float) -> None:
        self.readings = list(readings)

    def monotonic(self) -> float:
        return self.readings.pop(0) if self.readings else 0.0


UNCHANGED_LOOP = SimpleNamespace(run=lambda measurement, output: LoopOutcome("blocked", measurement))


def test_passing_run_fields(monkeypatch) -> None:
    _fake(monkeypatch, "5 passed in 1s", 0)
    fields = measure_executor_tests("/w", _FakeRepo(), "success")
    assert fields["test_pass_rate"] == 1.0
    assert (fields["tests_passed"], fields["tests_failed"], fields["tests_errored"], fields["test_exit_code"]) == (
        5,
        0,
        0,
        0,
    )
    assert fields["test_source"] == "stage_3"
    assert "test_run_error" not in fields


def test_failing_run_fields(monkeypatch) -> None:
    _fake(monkeypatch, "1 failed, 3 passed in 1s", 1)
    fields = measure_executor_tests("/w", _FakeRepo(), "success", failure_loop=lambda *_: UNCHANGED_LOOP)
    assert fields["test_pass_rate"] == 0.75
    assert fields["test_exit_code"] == 1


def test_unrunnable_run_records_null_and_error(monkeypatch) -> None:
    _fake(monkeypatch, "", 0, raises=FileNotFoundError(2, "missing", "uv"))
    fields = measure_executor_tests("/w", _FakeRepo(), "success", failure_loop=lambda *_: UNCHANGED_LOOP)
    assert fields["test_pass_rate"] is None
    assert fields["test_run_error"]


def test_unmeasured_fields_keep_null_rate_and_error() -> None:
    from sandbox_executor.entrypoint.test_measurement import TestMeasurement

    fields = measurement_fields(TestMeasurement(None, None, None, None, 124, "timed out", ""))
    assert fields["test_pass_rate"] is None and fields["test_run_error"] == "timed out"
    assert fields["test_mode"] == "full" and "test_seconds" not in fields


@pytest.mark.parametrize("mode", ["targeted", "full"])
def test_measurement_fields_record_the_mode_and_the_seconds_rounded_to_milliseconds(mode: str) -> None:
    from sandbox_executor.entrypoint.test_measurement import TestMeasurement

    fields = measurement_fields(TestMeasurement(1.0, 3, 0, 0, 0, None, "", mode=mode, seconds=1.23456))

    assert (fields["test_mode"], fields["test_seconds"]) == (mode, 1.235)
    assert "test_run_error" not in fields


def test_the_default_failure_loop_reruns_the_selection_it_is_given() -> None:
    reruns: list[str] = []

    loop = executor_test_run.default_failure_loop("/w", _FakeRepo("E-1/_"), run_selection=lambda: reruns.append("x"))
    loop.ports.run_selection()

    assert reruns == ["x"]


def test_non_success_status_is_not_measured(monkeypatch) -> None:
    _fake(monkeypatch, "", 0)
    assert measure_executor_tests("/w", _FakeRepo(), "failure") == {}


def test_failing_run_maps_the_failure_loop_outcome(monkeypatch, capsys) -> None:
    _fake(monkeypatch, "1 failed, 3 passed in 1s", 1)

    class _EnvironmentLoop:
        def run(self, measurement, output):
            rows = [{"action_id": "ACT-1"}]
            return LoopOutcome("blocked", measurement, "environment", rows, "environment failure", "opus-x")

    fields = measure_executor_tests("/w", _FakeRepo(), "success", failure_loop=lambda *_: _EnvironmentLoop())

    assert fields["test_pass_rate"] == 0.75
    assert fields["test_failure_classification"] == "environment"
    assert fields["test_failure_status"] == "blocked"
    assert fields["test_failure_rows"] == ["ACT-1"]
    assert fields["test_fix_tier"] == "opus-x"
    assert "Test failure blocked" in capsys.readouterr().err


def _request():
    from sandbox_executor.entrypoint.test_failure_loop import FixRequest

    return FixRequest("introduced", ("tests/test_a.py::test_x",), {}, "sig", "tier-x", 1)


def test_a_failed_fix_turn_verdict_stops_the_fix(monkeypatch) -> None:
    import pytest
    from sandbox_executor.entrypoint.conflict_resolver_verify import Verdict

    failed = Verdict("agent_failed", reason="agent turn exited with code 1")
    monkeypatch.setattr(executor_test_run, "run_agent_turn", lambda *_: failed)
    clock = executor_test_run._StageClock(None)
    fix = executor_test_run._fix_turn("/w", _FakeRepo(), executor_test_run.FixRunner("claude", "opus"), "b", clock)

    with pytest.raises(RuntimeError, match="exited with code 1"):
        fix(_request())


def test_the_fix_runner_reaches_the_fix_turn_and_an_alias_starts_at_its_tier(monkeypatch) -> None:
    turns: list[tuple[str, str]] = []
    monkeypatch.setattr(
        executor_test_run, "run_agent_turn", lambda _w, runner, model, _p: turns.append((runner, model))
    )
    repo = _FakeRepo("E-1/branch")

    loop = executor_test_run.default_failure_loop("/w", repo, executor_test_run.FixRunner("claude", "opus"))
    assert loop.ports.fix_turn is not None
    loop.ports.fix_turn(_request())

    assert loop.ports.start_tier == loop.ports.ladder[-1] != "opus"
    assert turns == [("claude", "tier-x")]


def test_the_stage_clock_reads_the_stage_timer_and_reserves_one_run_and_one_fix() -> None:
    from sandbox_executor.budgets import StageTimer

    now = [0.0]
    timer = StageTimer("execute", 1000.0, clock=lambda: now[0])
    now[0] = 400.0
    clock = executor_test_run._StageClock(timer)
    clock.longest_run, clock.longest_fix = 150.0, 200.0

    assert clock.remaining() == 250.0


def _init_repo(tmp_path: Path, *, target_branch: str = "main") -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_pre.py").write_text("def test_known(): assert False\n")
    (repo / "app.py").write_text("X = 1\n")
    checked_git(repo, "init", "-q", "-b", target_branch)
    checked_git(repo, "config", "user.name", "Test")
    checked_git(repo, "config", "user.email", "test@example.com")
    checked_git(repo, "add", ".")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    (repo / "app.py").write_text("X = 2\n")
    checked_git(repo, "commit", "-q", "-am", "unrelated change")
    return repo


def _pytest_excerpt(test_id: str, error: str) -> str:
    name = test_id.rsplit("::", 1)[-1]
    return f"___ {name} ___\nE   {error}\nFAILED {test_id} - {error}\n1 failed, 3 passed in 0.1s"


def _pre_existing_loop(
    *,
    test_id: str,
    classification: str = FailureClass.PRE_EXISTING.value,
    same_error: str = "AssertionError: boom",
    base_error: str = "AssertionError: boom",
    target_ref: str = "main",
):
    same = RerunResult(passed=False, failing_ids=(test_id,), exit_code=1, output=_pytest_excerpt(test_id, same_error))
    base = RerunResult(passed=False, failing_ids=(test_id,), exit_code=1, output=_pytest_excerpt(test_id, base_error))
    diagnosis = Diagnosis(FailureClass(classification), same_env=same, base=base)

    class _Loop:
        ports = SimpleNamespace(base_rerun=SimpleNamespace(target_ref=target_ref))

        def run(self, measurement, output):
            return LoopOutcome(
                "blocked",
                measurement,
                classification=classification,
                failing_ids=(test_id,),
                diagnosis=diagnosis,
            )

    return lambda *_: _Loop()


def test_pre_existing_marker_emitted_only_when_verified_and_counts_match(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    test_id = "tests/test_pre.py::test_known"
    _fake(monkeypatch, "1 failed, 3 passed in 1s", 1)

    fields = measure_executor_tests(str(repo), _FakeRepo(), "success", failure_loop=_pre_existing_loop(test_id=test_id))

    assert fields["test_pre_existing_failures"] == [test_id]
    assert fields["test_failure_classification"] == "pre-existing"
    assert fields["test_pass_rate"] == 0.75
    assert fields["tests_failed"] == 1
    assert fields["tests_errored"] == 0
    assert fields["test_exit_code"] == 1


def test_pre_existing_marker_empty_on_count_mismatch(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    test_id = "tests/test_pre.py::test_known"
    _fake(monkeypatch, "2 failed, 3 passed in 1s", 1)

    fields = measure_executor_tests(str(repo), _FakeRepo(), "success", failure_loop=_pre_existing_loop(test_id=test_id))

    assert fields["test_pre_existing_failures"] == []
    assert fields["test_failure_classification"] == "pre-existing"


def test_pre_existing_marker_empty_when_introduced_or_signature_differs_or_file_touched(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _init_repo(tmp_path)
    test_id = "tests/test_pre.py::test_known"
    _fake(monkeypatch, "1 failed, 3 passed in 1s", 1)

    introduced = measure_executor_tests(
        str(repo),
        _FakeRepo(),
        "success",
        failure_loop=_pre_existing_loop(test_id=test_id, classification=FailureClass.INTRODUCED.value),
    )
    assert introduced["test_pre_existing_failures"] == []

    mismatch = measure_executor_tests(
        str(repo),
        _FakeRepo(),
        "success",
        failure_loop=_pre_existing_loop(test_id=test_id, base_error="ValueError: different"),
    )
    assert mismatch["test_pre_existing_failures"] == []

    (repo / "tests" / "test_pre.py").write_text("def test_known(): assert 1 == 2\n")
    touched = measure_executor_tests(
        str(repo), _FakeRepo(), "success", failure_loop=_pre_existing_loop(test_id=test_id)
    )
    assert touched["test_pre_existing_failures"] == []


def test_pre_existing_marker_respects_custom_target_ref(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path, target_branch="release")
    test_id = "tests/test_pre.py::test_known"
    _fake(monkeypatch, "1 failed, 3 passed in 1s", 1)

    fields = measure_executor_tests(
        str(repo), _FakeRepo(), "success", failure_loop=_pre_existing_loop(test_id=test_id, target_ref="release")
    )

    assert fields["test_pre_existing_failures"] == [test_id]


def test_pre_existing_marker_fails_closed_when_the_loop_target_ref_has_no_merge_base(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _init_repo(tmp_path, target_branch="release")
    test_id = "tests/test_pre.py::test_known"
    _fake(monkeypatch, "1 failed, 3 passed in 1s", 1)

    fields = measure_executor_tests(
        str(repo), _FakeRepo(), "success", failure_loop=_pre_existing_loop(test_id=test_id, target_ref="main")
    )

    assert fields["test_pre_existing_failures"] == []
    assert fields["test_failure_classification"] == "pre-existing"


def test_pre_existing_marker_fails_closed_when_the_changed_paths_lookup_raises(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from sandbox_executor.entrypoint import test_failure_classify

    repo = _init_repo(tmp_path)
    test_id = "tests/test_pre.py::test_known"
    _fake(monkeypatch, "1 failed, 3 passed in 1s", 1)

    def timed_out(*_args: object, **_kwargs: object) -> None:
        raise TimeoutError("Git command timed out after 60s: git merge-base")

    monkeypatch.setattr(test_failure_classify, "changed_paths_since_merge_base", timed_out)

    fields = measure_executor_tests(str(repo), _FakeRepo(), "success", failure_loop=_pre_existing_loop(test_id=test_id))

    assert fields["test_pre_existing_failures"] == []
    assert fields["test_failure_classification"] == "pre-existing"
    assert fields["test_failure_status"] == "blocked"
    assert (fields["test_pass_rate"], fields["tests_failed"], fields["test_exit_code"]) == (0.75, 1, 1)
    assert "pre-existing marker could not be computed: TimeoutError" in capsys.readouterr().err


def test_pre_existing_marker_is_capped_at_fifty_ids(tmp_path: Path) -> None:
    from sandbox_executor.entrypoint.test_measurement import TestMeasurement

    repo = _init_repo(tmp_path)
    test_ids = tuple(f"tests/test_pre.py::test_known_{number:02d}" for number in range(51))
    output = "\n".join(f"FAILED {test_id} - AssertionError: boom" for test_id in test_ids)
    rerun = RerunResult(passed=False, failing_ids=test_ids, exit_code=1, output=output)
    outcome = LoopOutcome(
        "blocked",
        TestMeasurement(0.0, 0, 50, 1, 1, "", ""),
        classification=FailureClass.PRE_EXISTING.value,
        failing_ids=test_ids,
        diagnosis=Diagnosis(FailureClass.PRE_EXISTING, same_env=rerun, base=rerun),
    )

    marked = executor_test_run._pre_existing_failures(str(repo), "main", outcome)

    assert marked == list(test_ids[:50])


def test_a_first_run_above_80_percent_of_the_timeout_is_flagged(monkeypatch, capsys) -> None:
    _fake(monkeypatch, "5 passed in 1s", 0)
    monkeypatch.setattr(executor_test_run, "time", _Clock(0.0, 1400.0))
    fields = measure_executor_tests("/w", _FakeRepo(), "success")
    assert fields["test_duration_seconds"] == 1400.0
    assert fields["test_timeout_seconds"] == 1680.0
    assert fields["test_duration_fraction_of_timeout"] == round(1400.0 / 1680.0, 4)
    assert fields["test_duration_over_budget"] is True
    assert not PEAK_KEYS & fields.keys()
    err = capsys.readouterr().err
    assert err.count("Warning: the full test suite took 1400 s, above 80% of its 1680 s timeout") == 1


def test_a_first_run_within_budget_is_not_flagged(monkeypatch, capsys) -> None:
    _fake(monkeypatch, "5 passed in 1s", 0)
    monkeypatch.setattr(executor_test_run, "time", _Clock(0.0, 900.0))
    fields = measure_executor_tests("/w", _FakeRepo(), "success")
    assert fields["test_duration_over_budget"] is False
    assert "Warning: the full test suite" not in capsys.readouterr().err


def test_a_peak_above_85_percent_of_the_memory_limit_is_flagged(monkeypatch, capsys) -> None:
    _fake(monkeypatch, "5 passed in 1s", 0)
    monkeypatch.setattr(executor_test_run, "time", _Clock(0.0, 900.0))
    monkeypatch.setattr(executor_test_run, "peak_memory_fraction", lambda: 0.9)
    fields = measure_executor_tests("/w", _FakeRepo(), "success")
    assert fields["test_peak_memory_fraction"] == 0.9
    assert fields["test_peak_memory_over_budget"] is True
    err = capsys.readouterr().err
    warning = "Warning: the container peaked at 90% of its memory limit by the end of the full test suite, above 85%"
    assert err.count(warning) == 1


def test_a_peak_within_budget_is_recorded_without_a_warning(monkeypatch, capsys) -> None:
    _fake(monkeypatch, "5 passed in 1s", 0)
    monkeypatch.setattr(executor_test_run, "time", _Clock(0.0, 900.0))
    monkeypatch.setattr(executor_test_run, "peak_memory_fraction", lambda: 0.8)
    fields = measure_executor_tests("/w", _FakeRepo(), "success")
    assert fields["test_peak_memory_over_budget"] is False
    assert "peaked at" not in capsys.readouterr().err
