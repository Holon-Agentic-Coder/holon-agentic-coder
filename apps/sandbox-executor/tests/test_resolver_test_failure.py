import argparse
import os
import subprocess
from collections.abc import Iterator
from functools import partial
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import (
    resolver_test_failure,
    review_loop,
    review_loop_resolver,
    review_loop_verify,
    test_failure_classify,
)
from sandbox_executor.entrypoint.failure_records import FULL_TEXT_OPTIONS, RECORD_RERUN_COMMAND
from sandbox_executor.entrypoint.targeted_test_mode import ReviewTestRun
from sandbox_executor.entrypoint.test_failure_classify import RerunResult
from sandbox_executor.entrypoint.test_failure_loop import LoopPorts, TestFailureLoop
from sandbox_executor.entrypoint.test_failure_record import STAGE_4, TestFailureEvidence
from sandbox_executor.entrypoint.test_measurement import measure_from_result
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS, drained
from sandbox_executor.last_test_run import (
    KIND_RESOLVER_PRE_PUSH,
    FailedTests,
    forget_test_runs,
    last_failed_tests,
    ran_tests,
    suite_run_kind,
)
from sandbox_executor.resolver_result import PREPARATION_FAILED, TEST_RUNS_KEY, read_container_resolver_result


@pytest.fixture(autouse=True)
def _no_leaked_pre_push_runs() -> Iterator[None]:
    RESOLVER_PRE_PUSH_RUNS.clear()
    forget_test_runs()
    yield
    RESOLVER_PRE_PUSH_RUNS.clear()
    forget_test_runs()


ALPHA = "tests/test_a.py::test_alpha"
FAILING_OUTPUT = f"E       assert 1 == 2\nFAILED {ALPHA} - assert 1 == 2\n1 failed, 2 passed in 0.1s"


def _fake_run(args, cwd=None, env=None, check=True):
    if args[0] == "uv" and args[-1] == "test":
        return subprocess.CompletedProcess(args, 1, stdout=FAILING_OUTPUT, stderr="")
    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


def _install_loop(monkeypatch, recorded: list[TestFailureEvidence]) -> None:
    def record(evidence: TestFailureEvidence) -> dict:
        recorded.append(evidence)
        return {"action_id": f"ACT-{len(recorded)}"}

    def loop(_repo_dir: str) -> TestFailureLoop:
        return TestFailureLoop(
            LoopPorts(
                run_selection=lambda: (_ for _ in ()).throw(AssertionError("no full re-run expected")),
                rerun_ids=lambda ids, env: RerunResult(passed=False, failing_ids=(ALPHA,), exit_code=1),
                base_rerun=lambda ids: RerunResult(passed=True),
                record=record,
                stage=STAGE_4,
            )
        )

    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", loop)


def test_failing_pre_push_tests_are_recorded_and_classified(tmp_path: Path, monkeypatch) -> None:
    recorded: list[TestFailureEvidence] = []
    _install_loop(monkeypatch, recorded)

    monkeypatch.setattr(review_loop, "run_cmd", _fake_run)
    lint_ok, tests_ok, message = review_loop._verify_before_push(str(tmp_path))

    assert lint_ok and not tests_ok and message is not None
    assert message.startswith("Resolver pre-push test failed (exit code 1)")
    assert "Test failure classification: introduced; ledger rows: ACT-1." in message
    assert recorded and recorded[0].stage == STAGE_4 and recorded[0].failing_ids == (ALPHA,)


def test_a_broken_diagnosis_keeps_the_verification_error(tmp_path: Path, monkeypatch) -> None:
    def broken(_repo_dir: str) -> TestFailureLoop:
        raise RuntimeError("boom")

    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", broken)

    monkeypatch.setattr(review_loop, "run_cmd", _fake_run)
    _, tests_ok, message = review_loop._verify_before_push(str(tmp_path))

    assert not tests_ok and message is not None
    assert "Test failure classification" not in message
    assert drained(RESOLVER_PRE_PUSH_RUNS) == [{"refused_failures": [ALPHA]}]


def test_the_default_loop_records_stage_4_rows_without_a_fix_turn(tmp_path: Path) -> None:
    loop = resolver_test_failure._default_resolver_failure_loop(str(tmp_path))

    assert loop.ports.stage == STAGE_4
    assert loop.ports.fix_turn is None
    assert loop.ports.record.args[0] == str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl")


def test_diagnose_resolver_failure_still_returns_the_classification_note(tmp_path: Path, monkeypatch) -> None:
    _install_loop(monkeypatch, [])

    note = resolver_test_failure.diagnose_resolver_failure(
        str(tmp_path), subprocess.CompletedProcess(["uv"], 1, stdout=FAILING_OUTPUT, stderr="")
    )

    assert note == "Test failure classification: introduced; ledger rows: ACT-1."


def test_the_serial_rerun_and_the_loop_rerun_use_the_record_command_and_only_the_loop_asks_for_full_text(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "uv.lock").write_text("")
    launches: list[tuple[list[str], str, dict]] = []

    def session(argv, cwd, _timeout, env):
        launches.append((argv, cwd, dict(env)))
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed in 0.1s", stderr="")

    recorded_rerun = partial(test_failure_classify.run_failing_ids, session=session)
    monkeypatch.setattr(resolver_test_failure, "run_failing_ids", recorded_rerun)

    result = resolver_test_failure._default_resolver_serial_rerun(str(tmp_path), (ALPHA,))

    [(argv, cwd, env)] = launches
    assert argv[: len(RECORD_RERUN_COMMAND)] == list(RECORD_RERUN_COMMAND)
    assert argv[-2].startswith("--junitxml=") and argv[-1] == ALPHA
    assert "-n" not in argv and not set(FULL_TEXT_OPTIONS) & set(argv)
    assert cwd == str(tmp_path)
    assert env["UV_FROZEN"] == "1"
    assert result.passed and result.ran

    compared = resolver_test_failure._default_resolver_failure_loop(str(tmp_path)).ports.rerun_ids((ALPHA,), {})
    compared_argv = launches[-1][0]
    assert set(FULL_TEXT_OPTIONS) <= set(compared_argv)
    assert len(compared_argv) == len(argv) + len(FULL_TEXT_OPTIONS)
    assert compared.records is not None and not compared.records.readable


CRASH_OUTPUT = f"{FAILING_OUTPUT}\n[gw0] node down: worker 'gw0' crashed while running '{ALPHA}'"


CRASH_RUN = subprocess.CompletedProcess(["uv"], 1, stdout=CRASH_OUTPUT, stderr="")
FAILING_RUN = subprocess.CompletedProcess(["uv"], 1, stdout=FAILING_OUTPUT, stderr="")


def test_a_crash_only_serial_rerun_is_reported_as_its_own_entry(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        resolver_test_failure, "resolver_serial_rerun", lambda _repo, _ids: RerunResult(passed=True, seconds=4.0)
    )

    verdict = resolver_test_failure.resolver_test_verdict(str(tmp_path), CRASH_RUN)

    assert verdict.cleared
    assert verdict.test_runs == (
        {
            "source": "serial_rerun",
            "test_mode": "targeted",
            "test_seconds": 4.0,
            "cleared_failures": ["tests/test_a.py::test_alpha"],
        },
    )


@pytest.mark.parametrize(
    "session_end",
    [
        "2 failed, 1 passed in 0.1s",
        "1 failed, 1 error in 0.1s",
        "!!!!!!!! _pytest.outcomes.Exit: stop !!!!!!!!\n1 failed, 2 passed in 0.1s",
        "",
    ],
    ids=["unnamed_failure", "unnamed_error", "pytest_exit", "missing_footer"],
)
def test_a_worker_crash_in_an_unexplained_session_starts_no_rerun_and_adds_no_run_entry(
    tmp_path: Path, monkeypatch, session_end: str
) -> None:
    monkeypatch.setattr(
        resolver_test_failure,
        "resolver_serial_rerun",
        lambda _repo, _ids: (_ for _ in ()).throw(AssertionError("no serial re-run expected")),
    )
    crash = f"FAILED {ALPHA} - assert 1 == 2\n[gw0] node down: worker 'gw0' crashed while running '{ALPHA}'"
    run = subprocess.CompletedProcess(["uv"], 1, stdout=f"{crash}\n{session_end}", stderr="")

    verdict = resolver_test_failure.resolver_test_verdict(str(tmp_path), run)

    assert not verdict.cleared
    assert "initial test session did not end with explained test failures" in verdict.note
    assert verdict.test_runs == ({"refused_failures": [ALPHA]},)


def _install_flaky_then_failing_loop(monkeypatch) -> None:
    passed_then_failed = [RerunResult(passed=True, seconds=1.5), RerunResult(passed=False, seconds=2.5)]

    def loop(_repo_dir: str) -> TestFailureLoop:
        return TestFailureLoop(
            LoopPorts(
                run_selection=lambda: (_ for _ in ()).throw(AssertionError("no selection re-run expected")),
                rerun_ids=lambda ids, env: passed_then_failed.pop(0),
                base_rerun=lambda ids: RerunResult(passed=True),
                record=lambda _evidence: None,
                stage=STAGE_4,
            )
        )

    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", loop)


def test_a_flaky_serial_fallback_clear_names_the_failure_as_cleared_and_never_as_refused(
    tmp_path: Path, monkeypatch
) -> None:
    _install_flaky_then_failing_loop(monkeypatch)
    monkeypatch.setattr(
        resolver_test_failure, "resolver_serial_rerun", lambda _repo, _ids: RerunResult(passed=True, seconds=2.0)
    )

    verdict = resolver_test_failure.resolver_test_verdict(str(tmp_path), FAILING_RUN)

    assert verdict.cleared
    assert [(entry["source"], entry.get("cleared_failures")) for entry in verdict.test_runs] == [
        ("rerun_same_env", None),
        ("flaky_rerun", None),
        ("serial_rerun", [ALPHA]),
    ]
    assert all("refused_failures" not in entry for entry in verdict.test_runs)


def test_diagnosis_reruns_block_flaky_when_selection_does_not_pass(tmp_path: Path, monkeypatch) -> None:
    _install_flaky_then_failing_loop(monkeypatch)
    monkeypatch.setattr(
        resolver_test_failure,
        "resolver_serial_rerun",
        lambda _repo, _ids: (_ for _ in ()).throw(AssertionError("no serial fallback expected")),
    )

    parallel_run = subprocess.CompletedProcess(["uv"], 1, stdout=f"[gw0] {FAILING_OUTPUT}", stderr="")
    verdict = resolver_test_failure.resolver_test_verdict(str(tmp_path), parallel_run)

    assert not verdict.cleared
    assert [(entry["source"], entry["test_seconds"]) for entry in verdict.test_runs] == [
        ("rerun_same_env", 1.5),
        ("flaky_rerun", 2.5),
    ]
    assert verdict.test_runs[-1]["refused_failures"] == [ALPHA]
    assert verdict == resolver_test_failure.ResolverTestVerdict(verdict.cleared, verdict.note)


BETA = "tests/test_b.py::test_beta"
BETA_OUTPUT = f"=== short test summary info ===\nFAILED {BETA} - assert 3 == 4\n1 failed, 2 passed in 0.1s"


def _verdict_after_a_second_selection_run(
    monkeypatch, repo: Path, second: tuple[int, str], *, beta_is_flaky: bool, serial_passes: bool = True
) -> tuple[resolver_test_failure.ResolverTestVerdict, list[tuple[str, ...]]]:
    serial_calls: list[tuple[str, ...]] = []
    selection = measure_from_result(subprocess.CompletedProcess(["uv"], second[0], stdout=second[1], stderr=""))
    fails = RerunResult(passed=False, failing_ids=(ALPHA, BETA), exit_code=1)

    def serial_rerun(_repo: str, ids: tuple[str, ...]) -> RerunResult:
        serial_calls.append(ids)
        return RerunResult(passed=True, seconds=2.0) if serial_passes else fails

    def loop(_repo_dir: str) -> TestFailureLoop:
        return TestFailureLoop(
            LoopPorts(
                run_selection=lambda: (selection, second[1]),
                rerun_ids=lambda ids, _env: RerunResult(passed=True) if beta_is_flaky or BETA not in ids else fails,
                base_rerun=lambda ids: RerunResult(passed=False, failing_ids=ids, exit_code=1),
                record=lambda _evidence: None,
                stage=STAGE_4,
            )
        )

    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", loop)
    monkeypatch.setattr(resolver_test_failure, "resolver_serial_rerun", serial_rerun)
    return resolver_test_failure.resolver_test_verdict(str(repo), FAILING_RUN), serial_calls


@pytest.mark.parametrize("serial_passes", [True, False])
def test_a_selection_rerun_that_fails_with_another_test_puts_both_through_the_serial_rerun_and_names_both(
    tmp_path: Path, monkeypatch, serial_passes: bool
) -> None:
    verdict, serial_calls = _verdict_after_a_second_selection_run(
        monkeypatch, tmp_path, (1, BETA_OUTPUT), beta_is_flaky=True, serial_passes=serial_passes
    )

    assert verdict.cleared is serial_passes
    assert serial_calls == [(ALPHA, BETA)]
    assert ALPHA in verdict.note and BETA in verdict.note
    named = {key: names for entry in verdict.test_runs for key, names in entry.items() if key.endswith("_failures")}
    assert named == {"cleared_failures" if serial_passes else "refused_failures": [ALPHA, BETA]}


@pytest.mark.parametrize("others", [(), (ALPHA,), tuple(f"tests/test_c.py::test_{n}" for n in range(60))])
def test_a_selection_rerun_with_a_lasting_failure_the_first_run_did_not_have_refuses_and_names_every_failure(
    tmp_path: Path, monkeypatch, others: tuple[str, ...]
) -> None:
    lines = [f"FAILED {test_id} - assert 3 == 4" for test_id in (BETA, *others)]
    second = (1, "\n".join([*lines, f"{len(lines)} failed in 0.1s"]))
    verdict, serial_calls = _verdict_after_a_second_selection_run(monkeypatch, tmp_path, second, beta_is_flaky=False)

    assert not verdict.cleared and serial_calls == []
    assert "not all failing tests were compared" in verdict.note
    assert verdict.test_runs[-1]["refused_failures"] == sorted({ALPHA, BETA, *others})


@pytest.mark.parametrize(
    ("exit_code", "ending"),
    [
        (2, "!!!!!!!! _pytest.outcomes.Exit: stop !!!!!!!!"),
        (2, "!!!!!!!! KeyboardInterrupt !!!!!!!!"),
        (3, "INTERNALERROR> RuntimeError: internal"),
    ],
    ids=["pytest_exit", "interrupt", "internal_error"],
)
def test_a_selection_rerun_that_did_not_end_with_failed_tests_is_never_cleared_by_the_serial_rerun(
    tmp_path: Path, monkeypatch, exit_code: int, ending: str
) -> None:
    second = (exit_code, f"{ending}\n{BETA_OUTPUT}")
    verdict, serial_calls = _verdict_after_a_second_selection_run(monkeypatch, tmp_path, second, beta_is_flaky=True)

    assert not verdict.cleared and serial_calls == []
    assert "the selection re-run did not end with explained test failures" in verdict.note
    assert verdict.test_runs[-1]["refused_failures"] == [ALPHA, BETA]


def test_the_resolver_payload_carries_the_collected_reruns_once(tmp_path: Path) -> None:
    args = argparse.Namespace(target="pr", iteration=1)
    result = review_loop_resolver._ResolverRunOutcome(
        (), "sha", True, True, None, "", test_fields={"test_mode": "full", "test_seconds": 10.0}
    )
    entry = {"source": "serial_rerun", "test_mode": "targeted", "test_seconds": 4.0}
    RESOLVER_PRE_PUSH_RUNS.append(entry)

    first = review_loop_resolver._build_resolver_outcome(args, "branch", str(tmp_path), [], result)
    second = review_loop_resolver._build_resolver_outcome(args, "branch", str(tmp_path), [], result)

    assert (first["test_seconds"], first[TEST_RUNS_KEY]) == (10.0, [entry])
    assert TEST_RUNS_KEY not in second


def test_the_primary_pre_push_seconds_leave_the_reruns_out(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        resolver_test_failure, "resolver_serial_rerun", lambda _repo, _ids: RerunResult(passed=True, seconds=40.0)
    )
    monkeypatch.setattr(review_loop, "run_cmd", lambda args, **_kw: CRASH_RUN)
    tests = ReviewTestRun()

    verify_tests = partial(review_loop_verify._run_pre_push_tests, str(tmp_path), 1, review_loop.run_cmd)
    verify_tests(review_loop_verify._PrePushTests(("uv", "run", "task", "test"), {}), tests)

    assert tests.seconds is not None and tests.seconds < 40.0
    assert [entry["test_seconds"] for entry in drained(RESOLVER_PRE_PUSH_RUNS)] == [40.0]


BETA = "tests/test_b.py::test_beta"
HEAD = "a" * 40


def _container_result(**reported) -> dict:
    return {"resolver": True, "dispositions": [], "head_sha": HEAD, "lint_passed": True, **reported}


@pytest.mark.parametrize("rerun_with", ["serial", "loop"])
@pytest.mark.parametrize(("exit_code", "expected"), [(0, None), (1, FailedTests((ALPHA,)))])
def test_a_resolver_rerun_is_recorded_whichever_path_starts_it(
    tmp_path: Path, monkeypatch, rerun_with: str, exit_code: int, expected: FailedTests | None
) -> None:
    def session(argv, _cwd, _timeout, _env):
        stdout = FAILING_OUTPUT if exit_code else "1 passed in 0.1s"
        return subprocess.CompletedProcess(argv, exit_code, stdout=stdout, stderr="")

    monkeypatch.setattr(test_failure_classify, "run_in_process_group", session)

    with suite_run_kind(KIND_RESOLVER_PRE_PUSH):
        if rerun_with == "serial":
            resolver_test_failure._default_resolver_serial_rerun(str(tmp_path), (ALPHA,))
        else:
            loop = resolver_test_failure._default_resolver_failure_loop(str(tmp_path))
            loop.ports.rerun_ids((ALPHA,), dict(os.environ))

    assert ran_tests()
    assert last_failed_tests() == expected


def test_two_parallel_passes_that_fail_on_different_tests_are_both_named() -> None:
    for failed_test in (ALPHA, BETA):
        read_container_resolver_result(_container_result(tests_passed=False, failed_tests=[failed_test]), 1, HEAD)

    assert last_failed_tests() == FailedTests((ALPHA, BETA))


def test_a_passing_pass_beside_a_failing_one_keeps_the_failed_test_named() -> None:
    read_container_resolver_result(_container_result(tests_passed=False, failed_tests=[ALPHA]), 1, HEAD)
    passing = _container_result(tests_passed=True, test_mode="full", test_seconds=2.0)
    read_container_resolver_result(passing, 0, HEAD)
    read_container_resolver_result({**passing, "head_sha": "b" * 40}, 0, HEAD)

    assert last_failed_tests() == FailedTests((ALPHA,))


def test_a_passing_full_pass_is_recorded_without_a_name() -> None:
    read_container_resolver_result(_container_result(tests_passed=True, test_mode="full", test_seconds=2.0), 0, HEAD)

    assert ran_tests() and last_failed_tests() is None


def test_a_failing_pass_without_ids_says_that_no_test_name_was_found() -> None:
    read_container_resolver_result(_container_result(tests_passed=False, error="tests failed"), 1, HEAD)

    assert last_failed_tests() == FailedTests(())


@pytest.mark.parametrize(
    "data",
    [
        {"error": f"{PREPARATION_FAILED} (checkout): no such commit", "dispositions": [], "tests_passed": False},
        {"iteration": 1, "findings": []},
        _container_result(lint_passed=False, tests_passed=False, test_mode="full"),
        _container_result(tests_passed=False, test_mode="full", error="could not register new files"),
        _container_result(tests_passed=True, test_mode="targeted", test_seconds=0.0, test_run_error="no tests"),
    ],
    ids=["failed_preparation", "no_result", "failed_lint", "not_started", "not_measured"],
)
def test_a_pass_that_ran_no_test_records_nothing(data: dict) -> None:
    read_container_resolver_result(data, 1, HEAD)

    assert not ran_tests()
