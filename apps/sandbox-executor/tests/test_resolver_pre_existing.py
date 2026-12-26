import logging
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import resolver_test_failure, review_loop
from sandbox_executor.entrypoint.review_failure_detail import MAX_NAMED_FAILURES
from sandbox_executor.entrypoint.test_failure_classify import FailureClass, RerunResult, run_failing_ids
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome, LoopPorts, TestFailureLoop
from sandbox_executor.entrypoint.test_failure_record import STAGE_4, TestFailureEvidence
from sandbox_executor.entrypoint.test_measurement import measure_from_result

from tests.process_helpers import checked_git, failed_suite_run

PRE_EXISTING_ID = "tests/test_pre.py::test_known"
NEW_ID = "tests/test_new.py::test_introduced"
UNTRACKED_ID = "tests/test_untracked.py::test_fresh"


def _init_repo(tmp_path: Path, *, target_branch: str = "main") -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_pre.py").write_text("def test_known(): assert False\n")
    (repo / "tests" / "test_new.py").write_text("def test_introduced(): assert True\n")
    (repo / "app.py").write_text("VALUE = 1\n")
    checked_git(repo, "init", "-q", "-b", target_branch)
    checked_git(repo, "config", "user.name", "Resolver Test")
    checked_git(repo, "config", "user.email", "resolver@example.com")
    checked_git(repo, "add", ".")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    (repo / "app.py").write_text("VALUE = 2\n")
    checked_git(repo, "commit", "-q", "-am", "unrelated app change")
    return repo


def _pytest_output(failures: list[tuple[str, str]]) -> str:
    sections: list[str] = []
    summaries: list[str] = []
    for test_id, error_line in failures:
        test_name = test_id.rsplit("::", 1)[-1]
        sections.append(f"___ {test_name} ___\nE   {error_line}")
        summaries.append(f"FAILED {test_id} - {error_line}")
    return "\n".join([*sections, *summaries, f"{len(failures)} failed, 2 passed in 0.1s"])


def _install_test_output(monkeypatch, output: str) -> None:
    def fake_run(args, cwd=None, env=None, check=True):
        if args[0] == "uv" and args[-1] == "test":
            return failed_suite_run(output)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(review_loop, "run_cmd", fake_run)


def _install_serial_rerun_spy(monkeypatch) -> list[tuple[str, tuple[str, ...]]]:
    calls: list[tuple[str, tuple[str, ...]]] = []

    def serial_rerun(repo_dir: str, ids: tuple[str, ...]) -> RerunResult:
        calls.append((repo_dir, ids))
        return RerunResult(passed=True)

    monkeypatch.setattr(resolver_test_failure, "resolver_serial_rerun", serial_rerun)
    return calls


class _FakeBaseRerun:
    def __init__(self, result: RerunResult, target_ref: str = "main") -> None:
        self.result = result
        self.target_ref = target_ref

    def __call__(self, ids: tuple[str, ...]) -> RerunResult:
        return self.result


def _install_loop(
    monkeypatch,
    *,
    same_env: RerunResult,
    base: RerunResult,
    target_ref: str = "main",
    scrubbed: RerunResult | None = None,
) -> list[TestFailureEvidence]:
    recorded: list[TestFailureEvidence] = []
    scrubbed_result = scrubbed or same_env

    def record(evidence: TestFailureEvidence) -> dict[str, str]:
        recorded.append(evidence)
        return {"action_id": f"ACT-{len(recorded)}"}

    def loop(_repo_dir: str) -> TestFailureLoop:
        reruns = iter((same_env, scrubbed_result))

        return TestFailureLoop(
            LoopPorts(
                run_selection=lambda: (_ for _ in ()).throw(AssertionError("no full re-run expected")),
                rerun_ids=lambda _ids, _env: next(reruns, scrubbed_result),
                base_rerun=_FakeBaseRerun(base, target_ref=target_ref),
                record=record,
                stage=STAGE_4,
            )
        )

    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", loop)
    return recorded


def test_pre_existing_only_failure_clears_the_gate(tmp_path: Path, monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=review_loop.logger.name)
    repo = _init_repo(tmp_path)
    same_out = (
        "___ test_known ___\n"
        "tests/test_pre.py:10: in test_known\n"
        "E   AssertionError: boom at 0x1111 in /tmp/run1/f.py\n"
        f"FAILED {PRE_EXISTING_ID} - AssertionError: boom at 0x1111 in /tmp/run1/f.py\n"
        "1 failed, 2 passed in 0.1s"
    )
    base_out = (
        "___ test_known ___\n"
        "tests/test_pre.py:42: in test_known\n"
        "E   AssertionError: boom at 0x2222 in /tmp/run2/f.py\n"
        f"FAILED {PRE_EXISTING_ID} - AssertionError: boom at 0x2222 in /tmp/run2/f.py\n"
        "1 failed, 2 passed in 0.1s"
    )
    same = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=same_out)
    base = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=base_out)
    recorded = _install_loop(monkeypatch, same_env=same, base=base)
    serial_calls = _install_serial_rerun_spy(monkeypatch)
    _install_test_output(monkeypatch, same_out)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same_out))

    assert verdict.cleared is True
    assert "Test failure classification: pre-existing; ledger rows: ACT-1." in verdict.note
    assert "not blocking" in verdict.note.lower()
    assert PRE_EXISTING_ID in verdict.note
    assert serial_calls == []
    assert recorded[-1].classification == FailureClass.PRE_EXISTING.value

    assert review_loop._verify_before_push(str(repo)) == (True, True, None)
    assert "Resolver pre-push test failure cleared:" in caplog.text
    assert PRE_EXISTING_ID in caplog.text
    assert serial_calls == []
    assert recorded[-1].classification == FailureClass.PRE_EXISTING.value


def test_introduced_failure_blocks_the_gate(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    out = _pytest_output([(NEW_ID, "AssertionError: new regression")])
    same = RerunResult(passed=False, failing_ids=(NEW_ID,), exit_code=1, output=out)
    _install_loop(monkeypatch, same_env=same, base=RerunResult(passed=True))
    _install_serial_rerun_spy(monkeypatch)
    _install_test_output(monkeypatch, out)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(out))
    assert verdict.cleared is False
    assert "Test failure classification: introduced; ledger rows: ACT-1." in verdict.note

    lint_ok, tests_ok, message = review_loop._verify_before_push(str(repo))
    assert lint_ok is True and tests_ok is False and message is not None


def test_mixed_pre_existing_and_new_failure_blocks_the_gate(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    both_out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: old"), (NEW_ID, "AssertionError: new")])
    base_out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: old")])
    same = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID, NEW_ID), exit_code=1, output=both_out)
    base = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=base_out)
    _install_loop(monkeypatch, same_env=same, base=base)
    _install_serial_rerun_spy(monkeypatch)
    _install_test_output(monkeypatch, both_out)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(both_out))
    assert verdict.cleared is False
    assert "Test failure classification: introduced" in verdict.note

    lint_ok, tests_ok, message = review_loop._verify_before_push(str(repo))
    assert lint_ok is True and tests_ok is False and message is not None


def _touch_committed(repo: Path) -> str:
    (repo / "tests" / "test_pre.py").write_text("def test_known(): assert 1 == 2\n")
    checked_git(repo, "commit", "-q", "-am", "touch pre-existing test")
    return PRE_EXISTING_ID


def _touch_staged(repo: Path) -> str:
    (repo / "tests" / "test_pre.py").write_text("def test_known(): assert 1 == 3\n")
    checked_git(repo, "add", "tests/test_pre.py")
    return PRE_EXISTING_ID


def _touch_unstaged(repo: Path) -> str:
    (repo / "tests" / "test_pre.py").write_text("def test_known(): assert 1 == 4\n")
    return PRE_EXISTING_ID


def _touch_untracked(repo: Path) -> str:
    (repo / "tests" / "test_untracked.py").write_text("def test_fresh(): assert False\n")
    return UNTRACKED_ID


@pytest.mark.parametrize(
    "mutator",
    [_touch_committed, _touch_staged, _touch_unstaged, _touch_untracked],
    ids=["committed", "staged", "unstaged", "untracked"],
)
def test_touched_failing_test_file_blocks_the_gate(tmp_path: Path, monkeypatch, mutator: Callable[[Path], str]) -> None:
    repo = _init_repo(tmp_path)
    test_id = mutator(repo)
    out = _pytest_output([(test_id, "AssertionError: same")])
    rerun = RerunResult(passed=False, failing_ids=(test_id,), exit_code=1, output=out)
    _install_loop(monkeypatch, same_env=rerun, base=rerun)
    serial_calls = _install_serial_rerun_spy(monkeypatch)
    _install_test_output(monkeypatch, out)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(out))
    assert verdict.cleared is False
    assert "a failing test file was changed" in verdict.note
    assert serial_calls == []

    lint_ok, tests_ok, message = review_loop._verify_before_push(str(repo))
    assert lint_ok is True and tests_ok is False and message is not None
    assert "a failing test file was changed" in message


def test_signature_mismatch_with_base_fails_closed(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    same_out = _pytest_output([(PRE_EXISTING_ID, "ValueError: new failure mode")])
    base_out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: old failure mode")])
    same = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=same_out)
    base = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=base_out)
    _install_loop(monkeypatch, same_env=same, base=base)
    _install_serial_rerun_spy(monkeypatch)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same_out))
    assert verdict.cleared is False
    assert "failure signatures differ from the base" in verdict.note


def test_missing_diagnosis_or_empty_rerun_output_fails_closed(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: boom")])
    empty = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output="")
    _install_loop(monkeypatch, same_env=empty, base=empty)
    _install_serial_rerun_spy(monkeypatch)

    empty_verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(out))
    assert empty_verdict.cleared is False
    assert "failure signatures differ from the base" in empty_verdict.note

    outcome_without_diagnosis = LoopOutcome(
        status="blocked",
        measurement=measure_from_result(failed_suite_run(out)),
        classification=FailureClass.PRE_EXISTING.value,
        failing_ids=(PRE_EXISTING_ID,),
        diagnosis=None,
    )
    verdict = resolver_test_failure._loop_verdict(str(repo), outcome_without_diagnosis, None, (PRE_EXISTING_ID,))
    assert verdict.cleared is False
    assert "tests did not all fail on the base" in verdict.note


def test_unverifiable_changed_paths_fail_closed(tmp_path: Path, monkeypatch) -> None:
    out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: boom")])
    rerun = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=out)
    _install_serial_rerun_spy(monkeypatch)

    _install_loop(monkeypatch, same_env=rerun, base=rerun)
    non_repo = resolver_test_failure.resolver_test_verdict(str(tmp_path), failed_suite_run(out))
    assert non_repo.cleared is False
    assert "changed files could not be read" in non_repo.note

    repo = _init_repo(tmp_path)
    _install_loop(monkeypatch, same_env=rerun, base=rerun, target_ref="nonexistent-branch")
    bad_ref = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(out))
    assert bad_ref.cleared is False
    assert "changed files could not be read" in bad_ref.note


def test_custom_target_ref_is_used_for_merge_base(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path, target_branch="release")
    out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: boom")])
    rerun = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=out)
    _install_loop(monkeypatch, same_env=rerun, base=rerun, target_ref="release")
    _install_serial_rerun_spy(monkeypatch)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(out))
    assert verdict.cleared is True


def test_cleared_note_caps_named_failures_at_max(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    ids = tuple(f"tests/test_pre.py::test_known_{index:02d}" for index in range(MAX_NAMED_FAILURES + 2))
    out = _pytest_output([(test_id, f"AssertionError: fail {index}") for index, test_id in enumerate(ids)])
    rerun = RerunResult(passed=False, failing_ids=ids, exit_code=1, output=out)
    _install_loop(monkeypatch, same_env=rerun, base=rerun)
    _install_serial_rerun_spy(monkeypatch)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(out))

    assert verdict.cleared is True
    for test_id in ids[:MAX_NAMED_FAILURES]:
        assert test_id in verdict.note
    for test_id in ids[MAX_NAMED_FAILURES:]:
        assert test_id not in verdict.note


def _rerun_at(cwd: str, output: str) -> RerunResult:
    return run_failing_ids(
        (PRE_EXISTING_ID,),
        {},
        cwd,
        lambda argv, _cwd, _timeout, _env: subprocess.CompletedProcess(argv, 1, stdout=output, stderr=""),
    )


def test_tree_root_paths_in_error_text_compare_as_same_failure(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    workspace_root = "/home/holon/workspace"
    snapshot_root = "/tmp/holon-test-base-abc123"
    same_out = _pytest_output([(PRE_EXISTING_ID, f"AssertionError: bad file {workspace_root}/docs/a.md")])
    base_out = _pytest_output([(PRE_EXISTING_ID, f"AssertionError: bad file {snapshot_root}/docs/a.md")])
    same = _rerun_at(workspace_root, same_out)
    base = _rerun_at(snapshot_root, base_out)
    _install_loop(monkeypatch, same_env=same, base=base)
    _install_serial_rerun_spy(monkeypatch)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same_out))

    assert verdict.cleared is True
    assert PRE_EXISTING_ID in verdict.note


def test_differing_relative_paths_under_tree_roots_still_block(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    snapshot_root = "/tmp/holon-test-base-abc123"
    same_out = _pytest_output([(PRE_EXISTING_ID, f"AssertionError: bad file {repo}/docs/new.md")])
    base_out = _pytest_output([(PRE_EXISTING_ID, f"AssertionError: bad file {snapshot_root}/docs/old.md")])
    same = _rerun_at(str(repo), same_out)
    base = _rerun_at(snapshot_root, base_out)
    _install_loop(monkeypatch, same_env=same, base=base)
    _install_serial_rerun_spy(monkeypatch)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same_out))

    assert verdict.cleared is False
    assert "failure signatures differ from the base" in verdict.note


def test_digits_only_message_difference_blocks_pre_existing_clear(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    same_out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: count 1 != 2")])
    base_out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: count 1 != 3")])
    same = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=same_out)
    base = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=base_out)
    _install_loop(monkeypatch, same_env=same, base=base)
    _install_serial_rerun_spy(monkeypatch)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same_out))

    assert verdict.cleared is False
    assert "failure signatures differ from the base" in verdict.note


def test_shortened_pytest_location_clears_pre_existing(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    same_out = _pytest_output([(PRE_EXISTING_ID, f"AssertionError: bad {repo}/apps/sandbox-executor/docs/a.md")])
    base_out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: bad .../sandbox-executor/docs/a.md")])
    same = _rerun_at(str(repo), same_out)
    base = _rerun_at("/tmp/holon-test-base-abc123", base_out)
    _install_loop(monkeypatch, same_env=same, base=base)
    _install_serial_rerun_spy(monkeypatch)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same_out))

    assert verdict.cleared is True


def test_base_setup_error_classifies_as_introduced_and_blocks(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    same_out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: real failure")])
    base_out = (
        "=== ERRORS ===\n"
        "___ ERROR at setup of test_known ___\n"
        "E   subprocess.CalledProcessError: git failed\n"
        f"ERROR {PRE_EXISTING_ID} - subprocess.CalledProcessError: git failed\n"
        "1 error in 0.1s"
    )
    same = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=same_out)
    base = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=base_out)
    recorded = _install_loop(monkeypatch, same_env=same, base=base)
    _install_serial_rerun_spy(monkeypatch)

    verdict = resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(same_out))

    assert verdict.cleared is False
    assert recorded[-1].classification == FailureClass.INTRODUCED.value
    assert recorded[-1].base_check == "unmeasured"


def test_parallel_only_and_unexplained_suite_failures_block(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    serial_out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: old")])
    parallel_out = _pytest_output([(PRE_EXISTING_ID, "AssertionError: old"), (NEW_ID, "AssertionError: race")])
    unexplained_out = (
        f"___ test_known ___\nE   AssertionError: old\nFAILED {PRE_EXISTING_ID} - AssertionError: old\n"
        "1 failed, 1 error in 0.1s"
    )
    rerun = RerunResult(passed=False, failing_ids=(PRE_EXISTING_ID,), exit_code=1, output=serial_out)
    _install_loop(monkeypatch, same_env=rerun, base=rerun)
    _install_serial_rerun_spy(monkeypatch)

    assert not resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(parallel_out)).cleared
    assert not resolver_test_failure.resolver_test_verdict(str(repo), failed_suite_run(unexplained_out)).cleared
