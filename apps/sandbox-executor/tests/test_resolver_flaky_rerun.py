import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import resolver_test_failure, review_loop
from sandbox_executor.entrypoint.review_failure_detail import MAX_NAMED_FAILURES
from sandbox_executor.entrypoint.review_loop_commit import _bounded_error_context
from sandbox_executor.entrypoint.review_verification import verification_error
from sandbox_executor.entrypoint.test_failure_classify import NOT_RUN, RerunResult
from sandbox_executor.entrypoint.test_failure_loop import LoopPorts, TestFailureLoop
from sandbox_executor.entrypoint.test_failure_record import STAGE_4, TestFailureEvidence
from sandbox_executor.entrypoint.test_measurement import measure_from_result

ALPHA = "tests/test_a.py::test_alpha"
BETA = "tests/test_b.py::test_beta"
GAMMA = "tests/test_c.py::test_gamma"
CRASH_OUTPUT = "\n".join(
    (
        "[gw3] node down: Not properly terminated",
        f"worker 'gw3' crashed while running '{ALPHA}'",
        f"\x1b[31m[gw3] FAILED {ALPHA}\x1b[0m",
        f"FAILED {BETA} - worker 'gw5' crashed while running '{BETA}'",
        "2 failed, 12112 passed in 600.0s",
    )
)
ASSERTION_OUTPUT = f"E       assert 1 == 2\nFAILED {GAMMA} - assert 1 == 2\n1 failed, 2 passed in 0.1s"
MIXED_OUTPUT = "\n".join(
    (
        f"worker 'gw3' crashed while running '{ALPHA}'",
        f"[gw3] FAILED {ALPHA}",
        f"FAILED {GAMMA} - assert 1 == 2",
        "2 failed, 2 passed in 0.1s",
    )
)


def _failing(output: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["uv", "run", "task", "test"], 1, stdout=output, stderr="")


def _install_test_output(monkeypatch, output: str) -> None:
    def fake_run(args, cwd=None, env=None, check=True):
        if args[0] == "uv" and args[-1] == "test":
            return _failing(output)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(review_loop, "run_cmd", fake_run)


def _install_serial_rerun(monkeypatch, result: RerunResult) -> list[tuple[str, tuple[str, ...]]]:
    calls: list[tuple[str, tuple[str, ...]]] = []

    def serial_rerun(repo_dir: str, ids: tuple[str, ...]) -> RerunResult:
        calls.append((repo_dir, ids))
        return result

    monkeypatch.setattr(resolver_test_failure, "resolver_serial_rerun", serial_rerun)
    return calls


def _scripted_rerun_ids(results: list[RerunResult]) -> Callable[..., RerunResult]:
    remaining = iter(results)
    return lambda ids, env: next(remaining, results[-1])


def _install_loop(monkeypatch, rerun_ids, base: RerunResult, selection_output: str = ASSERTION_OUTPUT) -> list[str]:
    loops_built: list[str] = []

    def record(evidence: TestFailureEvidence) -> dict:
        return {"action_id": f"ACT-{len(evidence.failing_ids)}-{evidence.classification}"}

    def loop(repo_dir: str) -> TestFailureLoop:
        loops_built.append(repo_dir)
        return TestFailureLoop(
            LoopPorts(
                run_selection=lambda: (measure_from_result(_failing(selection_output)), selection_output),
                rerun_ids=rerun_ids,
                base_rerun=lambda ids: base,
                record=record,
                stage=STAGE_4,
            )
        )

    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", loop)
    return loops_built


FAILS = RerunResult(passed=False, failing_ids=(GAMMA,), exit_code=1)
PASSES = RerunResult(passed=True)


def _install_flaky_loop(monkeypatch) -> list[str]:
    return _install_loop(monkeypatch, _scripted_rerun_ids([PASSES]), PASSES)


def test_worker_crash_only_failures_rerun_serially_and_push(tmp_path: Path, monkeypatch) -> None:
    _install_test_output(monkeypatch, CRASH_OUTPUT)
    calls = _install_serial_rerun(monkeypatch, PASSES)
    loops_built = _install_flaky_loop(monkeypatch)

    assert review_loop._verify_before_push(str(tmp_path)) == (True, True, None)
    assert calls == [(str(tmp_path), (ALPHA, BETA))]
    assert loops_built == []
    assert not (tmp_path / ".holon" / "review" / "verification" / "test.log").exists()


def test_a_crash_rerun_that_fails_again_halts_with_the_failing_names(tmp_path: Path, monkeypatch) -> None:
    _install_test_output(monkeypatch, CRASH_OUTPUT)
    calls = _install_serial_rerun(monkeypatch, RerunResult(passed=False, failing_ids=(BETA,), exit_code=1))
    _install_flaky_loop(monkeypatch)

    lint_ok, tests_ok, message = review_loop._verify_before_push(str(tmp_path))

    assert lint_ok and not tests_ok and message is not None
    assert message.startswith("Resolver pre-push test failed (exit code 1)")
    assert "Test failure classification: flaky" in message
    assert f"Serial rerun failed again: {BETA}." in message
    assert len(calls) == 1


def test_a_crash_mixed_with_an_assertion_failure_is_not_crash_only(tmp_path: Path, monkeypatch) -> None:
    _install_test_output(monkeypatch, MIXED_OUTPUT)
    calls = _install_serial_rerun(monkeypatch, PASSES)
    _install_loop(monkeypatch, _scripted_rerun_ids([FAILS]), PASSES)

    _, tests_ok, message = review_loop._verify_before_push(str(tmp_path))

    assert not tests_ok and message is not None
    assert "Test failure classification: introduced" in message
    assert calls == []


def test_a_flaky_classification_whose_serial_rerun_passes_clears_the_gate(tmp_path: Path, monkeypatch) -> None:
    _install_test_output(monkeypatch, ASSERTION_OUTPUT)
    calls = _install_serial_rerun(monkeypatch, PASSES)
    _install_flaky_loop(monkeypatch)

    assert review_loop._verify_before_push(str(tmp_path)) == (True, True, None)
    assert calls == [(str(tmp_path), (GAMMA,))]


@pytest.mark.parametrize(
    ("classification", "rerun_results", "base"),
    [
        ("introduced", [FAILS], PASSES),
        ("environment", [FAILS, PASSES], PASSES),
        ("pre-existing", [FAILS], FAILS),
    ],
)
def test_non_flaky_classifications_are_never_rerun(
    tmp_path: Path, monkeypatch, classification: str, rerun_results: list[RerunResult], base: RerunResult
) -> None:
    _install_test_output(monkeypatch, ASSERTION_OUTPUT)
    calls = _install_serial_rerun(monkeypatch, PASSES)
    _install_loop(monkeypatch, _scripted_rerun_ids(rerun_results), base)

    _, tests_ok, message = review_loop._verify_before_push(str(tmp_path))

    assert not tests_ok and message is not None
    assert f"Test failure classification: {classification}; ledger rows: " in message
    assert calls == []


def test_more_crashed_ids_than_can_be_named_are_not_rerun(tmp_path: Path, monkeypatch) -> None:
    ids = [f"tests/test_many.py::test_{index}" for index in range(MAX_NAMED_FAILURES + 1)]
    lines = [f"worker 'gw{index}' crashed while running '{test_id}'" for index, test_id in enumerate(ids)]
    lines += [f"[gw{index}] FAILED {test_id}" for index, test_id in enumerate(ids)]
    _install_test_output(monkeypatch, "\n".join([*lines, f"{len(ids)} failed, 5 passed in 1.0s"]))
    calls = _install_serial_rerun(monkeypatch, PASSES)

    _, tests_ok, _ = review_loop._verify_before_push(str(tmp_path))

    assert not tests_ok
    assert calls == []


def test_a_serial_rerun_that_could_not_run_does_not_clear(tmp_path: Path, monkeypatch) -> None:
    _install_serial_rerun(monkeypatch, NOT_RUN)

    verdict = resolver_test_failure.resolver_test_verdict(str(tmp_path), _failing(CRASH_OUTPUT))

    assert verdict == resolver_test_failure.ResolverTestVerdict(False, "Serial rerun could not run.")


def test_a_raising_serial_rerun_keeps_the_original_verification_error(tmp_path: Path, monkeypatch) -> None:
    def raising(_repo_dir: str, _ids: tuple[str, ...]) -> RerunResult:
        raise RuntimeError("boom")

    monkeypatch.setattr(resolver_test_failure, "resolver_serial_rerun", raising)
    _install_test_output(monkeypatch, CRASH_OUTPUT)

    assert not resolver_test_failure.resolver_test_verdict(str(tmp_path), _failing(CRASH_OUTPUT)).cleared
    _, tests_ok, message = review_loop._verify_before_push(str(tmp_path))

    assert not tests_ok
    assert message == verification_error(
        "test", _failing(CRASH_OUTPUT), _bounded_error_context, workspace=str(tmp_path)
    )
