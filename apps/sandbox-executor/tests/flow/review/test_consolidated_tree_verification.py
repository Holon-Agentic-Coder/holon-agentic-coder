from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.context import FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.pipeline_failed_tests import _attach_failed_tests
from sandbox_executor.flow.review import consolidated_verification
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.consolidated_verification import (
    _ConsolidatedTreeVerdict,
    _verify_consolidated_tree,
    _verify_targeted_tree,
)
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_consolidation import (
    _consolidate_with_verification,
    _ConsolidationRequest,
)
from sandbox_executor.flow.review.streaming_dispatch import (
    _run_streaming_pass,
    _StreamingConfig,
    _StreamingCoordinator,
)
from sandbox_executor.git import run_git
from sandbox_executor.last_test_run import (
    KIND_LOCAL,
    NO_TEST_NAME_FOUND,
    FailedTests,
    SuiteRun,
    forget_test_runs,
    last_failed_tests,
    record_suite_run,
)
from sandbox_executor.resolver_result import bounded_output_tail
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.review.test_streaming_buildup_and_collection import _init_real_repo, _run_e2e_streaming
from tests.test_failed_test_names import SECRET

HYGIENE, UNIT = "Test - Hygiene", "Test - Unit"
LINT_STEP, TEST_STEP = "uv run task lint", "uv run task test"


def _check(name: str) -> dict[str, Any]:
    return {"name": name, "bucket": "fail", "state": "FAIL", "link": ""}


def _failing_status() -> dict[str, Any]:
    checks = [_check(HYGIENE), _check(UNIT)]
    return {"source": "github_cli", "total": 2, "passed": 0, "failed": 2, "pending": 0, "checks": checks}


def _ci_inputs(probe: Callable[[], dict[str, Any]] = _failing_status) -> CiInspectionInputs:
    policy = CiWaitPolicy(300.0, 5.0, clock=lambda: 0.0, sleep=lambda _seconds: None)
    return CiInspectionInputs(
        repo_dir="/nonexistent",
        review_target="feature/streaming",
        proxy_env={},
        github=None,
        test_gate=None,
        ci_policy=policy,
        probe_ci=probe,
        wait_registration=lambda *_args, **_kwargs: None,
        pr_allowed=True,
        ci_registration_timeout=None,
        ci_poll_interval=5.0,
        clock=lambda: 0.0,
        sleep=lambda _seconds: None,
        detail_lookup=lambda check: {"name": str(check.get("name") or ""), "failed_steps": ["Run hygiene"]},
        log_lookup=lambda _check: None,
    )


def _init_git_repo(tmp_path: Path) -> tuple[Path, str]:
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    repo.mkdir(parents=True)
    env = _review_git_env(os.environ)
    run_git(["init", "--bare", str(remote)], cwd=str(tmp_path))
    run_git(["init", "-b", "feature/streaming"], cwd=str(repo))
    run_git(["remote", "add", "origin", str(remote)], cwd=str(repo))
    for name in ("alpha.py", "beta.py"):
        (repo / name).write_text("VAL = 1\n", encoding="utf-8")
    run_git(["add", "-A"], cwd=str(repo))
    run_git(["commit", "-m", "initial commit"], cwd=str(repo), env=env)
    run_git(["push", "-u", "origin", "feature/streaming"], cwd=str(repo))
    return repo, run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip()


def _resolver_for(base_sha: str) -> Callable[..., ResolverOutcome]:
    def resolver_fn(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        name = "alpha.py" if HYGIENE in findings[0].summary else "beta.py"
        (Path(worktree) / name).write_text("VAL = 2\n", encoding="utf-8")
        return ResolverOutcome(head_sha=base_sha, pushed=False, lint_passed=True, tests_passed=True)

    return resolver_fn


def _streaming_coordinator(tmp_path: Path, base_sha: str, verify_fn: Any, pushes: list[str]) -> _StreamingCoordinator:
    context = FlowContext(repo_dir=str(tmp_path / "repo"), execution_branch="feature/streaming")
    target = ReviewTarget(
        raw="feature/streaming", head_branch="feature/streaming", head_sha=base_sha, base_branch="main"
    )

    def push_fn(_ctx: FlowContext, _target: ReviewTarget, sha: str, _err: str | None) -> tuple[bool, str | None]:
        pushes.append(sha)
        return True, None

    return _StreamingCoordinator(
        _StreamingConfig(
            context=context,
            target=target,
            iteration=1,
            ci_inputs=_ci_inputs(),
            run_resolver_fn=_resolver_for(base_sha),
            push_fn=push_fn,
            verify_fn=verify_fn,
        )
    )


def _recorded_runner(results: dict[str, int], calls: list[tuple[Any, ...]]) -> Callable[..., Any]:
    def runner(args: Any, cwd: str, env: Any) -> subprocess.CompletedProcess[str]:
        calls.append((tuple(args), cwd, dict(env)))
        step = " ".join(args)
        return subprocess.CompletedProcess(list(args), results.get(step, 0), stdout="", stderr=f"{step} output")

    return runner


@pytest.fixture
def recorded_calls(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, int]], list[tuple[Any, ...]]]:
    def install(results: dict[str, int]) -> list[tuple[Any, ...]]:
        calls: list[tuple[Any, ...]] = []
        monkeypatch.setattr(consolidated_verification, "_runner", _recorded_runner(results, calls))
        return calls

    return install


@pytest.fixture(autouse=True)
def no_ambient_pytest_addopts(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: the Stage 3 test runner exports PYTEST_ADDOPTS=-rfE and the consolidated tree verifier copies the
    # why: process environment into its lint step environment, so an ambient value would leak into every child.
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)


def test_lint_runs_first_and_a_failing_lint_never_pays_for_the_suite(
    tmp_path: Path, recorded_calls: Callable[[dict[str, int]], list[tuple[Any, ...]]]
) -> None:
    calls = recorded_calls({LINT_STEP: 1})

    verdict = _verify_consolidated_tree(str(tmp_path))

    assert [" ".join(command) for command, _cwd, _env in calls] == [LINT_STEP]
    assert [cwd for _command, cwd, _env in calls] == [str(tmp_path)]
    assert verdict.lint_passed is False and verdict.tests_passed is False
    assert verdict.step == LINT_STEP and "uv run task lint output" in verdict.output_tail


def test_a_passing_tree_runs_lint_then_the_test_command_in_that_worktree(
    tmp_path: Path, recorded_calls: Callable[[dict[str, int]], list[tuple[Any, ...]]]
) -> None:
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    calls = recorded_calls({})

    verdict = _verify_consolidated_tree(str(tmp_path))

    assert [" ".join(command) for command, _cwd, _env in calls] == [LINT_STEP, TEST_STEP]
    assert all(cwd == str(tmp_path) for _command, cwd, _env in calls)
    assert all(env["UV_FROZEN"] == "1" for _command, _cwd, env in calls)
    assert "-rfE" in calls[1][2]["PYTEST_ADDOPTS"]
    assert "-rfE" not in calls[0][2].get("PYTEST_ADDOPTS", "")
    assert verdict.lint_passed is True and verdict.tests_passed is True
    assert verdict.step == "" and verdict.output_tail == ""


def test_an_ambient_failure_summary_flag_is_kept_and_not_duplicated_for_the_test_step(
    tmp_path: Path,
    recorded_calls: Callable[[dict[str, int]], list[tuple[Any, ...]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYTEST_ADDOPTS", "-rfE")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    calls = recorded_calls({})

    verdict = _verify_consolidated_tree(str(tmp_path))

    assert calls[0][2]["PYTEST_ADDOPTS"] == "-rfE"
    assert calls[1][2]["PYTEST_ADDOPTS"] == "-rfE"
    assert verdict.lint_passed is True and verdict.tests_passed is True


def test_an_ambient_option_without_the_summary_flag_gets_the_flag_appended_for_the_test_step_only(
    tmp_path: Path,
    recorded_calls: Callable[[dict[str, int]], list[tuple[Any, ...]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYTEST_ADDOPTS", "-q")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    calls = recorded_calls({})

    verdict = _verify_consolidated_tree(str(tmp_path))

    assert calls[0][2]["PYTEST_ADDOPTS"] == "-q"
    assert calls[1][2]["PYTEST_ADDOPTS"] == "-q -rfE"
    assert verdict.lint_passed is True and verdict.tests_passed is True


def test_a_failing_suite_is_reported_as_the_failing_step_with_its_bounded_tail(
    tmp_path: Path, recorded_calls: Callable[[dict[str, int]], list[tuple[Any, ...]]]
) -> None:
    recorded_calls({TEST_STEP: 1})

    verdict = _verify_consolidated_tree(str(tmp_path))

    assert verdict.lint_passed is False and verdict.tests_passed is False
    assert verdict.step == TEST_STEP and verdict.output_tail == f"{TEST_STEP} output"


def test_the_default_runner_observes_the_frozen_and_summary_overlay_in_a_real_child(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    env = consolidated_verification._short_summary_env(consolidated_verification._frozen_env(str(tmp_path)))

    result = consolidated_verification._run_in_tree(
        ("sh", "-c", 'printf \'%s %s\' "$UV_FROZEN" "$PYTEST_ADDOPTS"'), cwd=str(tmp_path), env=env
    )

    assert result.returncode == 0
    assert result.stdout.split() == ["1", "-rfE"]


def test_two_patches_that_each_pass_alone_are_not_pushed_when_the_combined_tree_fails(tmp_path: Path) -> None:
    repo, base_sha = _init_git_repo(tmp_path)
    pushes: list[str] = []
    coordinator = _streaming_coordinator(
        tmp_path, base_sha, lambda _tree: _ConsolidatedTreeVerdict(False, False, LINT_STEP, "boom"), pushes
    )

    outcome, _settled, _rerun, _resolved, _unseen = coordinator.run(_failing_status())

    assert pushes == []
    assert run_git(["rev-parse", "refs/heads/feature/streaming"], cwd=str(repo)).stdout.strip() == base_sha
    assert outcome.pushed is False and outcome.lint_passed is False and outcome.tests_passed is False
    assert outcome.head_sha == base_sha
    assert LINT_STEP in (outcome.error or "") and "boom" in (outcome.error or "")


def test_a_passing_combined_tree_is_pushed_once_as_a_single_commit(tmp_path: Path) -> None:
    repo, base_sha = _init_git_repo(tmp_path)
    pushes: list[str] = []
    coordinator = _streaming_coordinator(tmp_path, base_sha, lambda _tree: _ConsolidatedTreeVerdict(True, True), pushes)

    outcome, _settled, _rerun, _resolved, _unseen = coordinator.run(_failing_status())

    assert len(pushes) == 1
    assert outcome.pushed is True and outcome.lint_passed is True and outcome.tests_passed is True
    assert run_git(["rev-list", "--count", f"{base_sha}..{outcome.head_sha}"], cwd=str(repo)).stdout.strip() == "1"
    assert (repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert (repo / "beta.py").read_text(encoding="utf-8") == "VAL = 2\n"


def test_a_failing_verdict_overrides_the_resolvers_own_pass_flags(tmp_path: Path) -> None:
    _repo, base_sha = _init_git_repo(tmp_path)
    pushes: list[str] = []
    coordinator = _streaming_coordinator(
        tmp_path, base_sha, lambda _tree: _ConsolidatedTreeVerdict(False, True, LINT_STEP, "lint"), pushes
    )

    outcome, _settled, _rerun, _resolved, _unseen = coordinator.run(_failing_status())

    assert outcome.lint_passed is False and pushes == []


def test_without_a_verifier_the_outcome_still_falls_back_to_the_resolver_flags(tmp_path: Path) -> None:
    _repo, base_sha = _init_git_repo(tmp_path)
    pushes: list[str] = []
    coordinator = _streaming_coordinator(tmp_path, base_sha, None, pushes)

    outcome, _settled, _rerun, _resolved, _unseen = coordinator.run(_failing_status())

    assert outcome.lint_passed is True and outcome.tests_passed is True and len(pushes) == 1


def test_run_streaming_pass_wires_the_consolidated_tree_verifier(
    tmp_path: Path, recorded_calls: Callable[[dict[str, int]], list[tuple[Any, ...]]]
) -> None:
    # why: the only non-mock seam proving _run_streaming_pass passes verify_fn=_verify_consolidated_tree; without
    # why: the wiring the combined tree would advance unverified and the recorded runner calls would never happen.
    repo, base_sha = _init_git_repo(tmp_path)
    calls = recorded_calls({TEST_STEP: 1})

    lint_pending = {"name": "Lint", "bucket": "pending", "state": "PENDING", "link": ""}
    lint_pass = {"name": "Lint", "bucket": "pass", "state": "SUCCESS", "link": ""}
    mixed = {**_failing_status(), "total": 3, "pending": 1, "checks": [*_failing_status()["checks"], lint_pending]}
    settled = {**_failing_status(), "total": 3, "passed": 1, "checks": [*_failing_status()["checks"], lint_pass]}

    state = _ReviewLoopState.create(2, 5, False, review_target="feature/streaming")
    state.iteration = 2
    state.resolved_target = ReviewTarget(
        raw="feature/streaming", head_branch="feature/streaming", head_sha=base_sha, base_branch="main"
    )
    state.last_ci_status = mixed

    class _Recorder:
        def record(self, _iteration: int, _dispositions: Any) -> int:
            return 0

    class _Gate:
        def accept_resolver_evidence(self, _sha: str, _rejected: Any) -> None:
            return None

    rt = SimpleNamespace(
        context=FlowContext(repo_dir=str(repo), execution_branch="feature/streaming"),
        repo_dir=str(repo),
        resolver_enabled=True,
        effective_dry_run=False,
        ci_seams=_ci_inputs(lambda: dict(settled)),
        run_resolver_fn=_resolver_for(base_sha),
        test_gate=_Gate(),
        recorder=_Recorder(),
    )

    assert _run_streaming_pass(rt, state, []) is True

    assert [" ".join(command) for command, _cwd, _env in calls] == [LINT_STEP, TEST_STEP]
    assert run_git(["rev-parse", "refs/heads/feature/streaming"], cwd=str(repo)).stdout.strip() == base_sha
    assert int(state.last_ci_status.get("pending", 0)) == 0


def test_verification_runs_after_the_combined_commit_and_before_the_branch_advance(tmp_path: Path) -> None:
    repo, base_sha = _init_git_repo(tmp_path)
    patch = "diff --git a/alpha.py b/alpha.py\n--- a/alpha.py\n+++ b/alpha.py\n@@ -1 +1 @@\n-VAL = 1\n+VAL = 2\n"
    seen: list[tuple[str, str, str]] = []

    def verify(worktree: str) -> _ConsolidatedTreeVerdict:
        contents = (Path(worktree) / "alpha.py").read_text(encoding="utf-8")
        head = run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip()
        branch = run_git(["rev-parse", "refs/heads/feature/streaming"], cwd=worktree).stdout.strip()
        seen.append((contents, head, branch))
        return _ConsolidatedTreeVerdict(True, True)

    request = _ConsolidationRequest(str(repo), "feature/streaming", base_sha, [("alpha", patch)], "consolidate")
    head, applied, error = _consolidate_with_verification(request, verify)

    assert error is None and applied == ("alpha",)
    assert seen[0][0] == "VAL = 2\n"
    assert seen[0][1] == head and head != base_sha
    assert seen[0][2] == base_sha
    assert run_git(["rev-parse", "refs/heads/feature/streaming"], cwd=str(repo)).stdout.strip() == head


def _clock_recorded_in(calls: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch, *readings: float) -> None:
    unread = iter(readings)

    def monotonic() -> float:
        calls.append((("clock",), "", {}))
        return next(unread)

    monkeypatch.setattr(consolidated_verification, "time", SimpleNamespace(monotonic=monotonic))


@pytest.mark.parametrize(("test_exit", "tests_passed"), [(0, True), (1, False)])
def test_a_full_run_carries_the_full_mode_and_the_seconds_of_the_test_command_alone(
    tmp_path: Path,
    recorded_calls: Callable[[dict[str, int]], list[tuple[Any, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    test_exit: int,
    tests_passed: bool,
) -> None:
    calls = recorded_calls({TEST_STEP: test_exit})
    _clock_recorded_in(calls, monkeypatch, 100.0, 107.25)

    verdict = _verify_consolidated_tree(str(tmp_path))

    assert [" ".join(command) for command, _cwd, _env in calls] == [LINT_STEP, "clock", TEST_STEP, "clock"]
    assert verdict.tests_passed is tests_passed
    assert (verdict.test_mode, verdict.test_seconds) == ("full", 7.25)
    assert verdict.reported_test_run() == {"test_mode": "full", "test_seconds": 7.25}


def test_a_lint_failure_carries_no_mode_and_no_seconds_and_never_reads_the_clock(
    tmp_path: Path,
    recorded_calls: Callable[[dict[str, int]], list[tuple[Any, ...]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = recorded_calls({LINT_STEP: 1})
    _clock_recorded_in(calls, monkeypatch)

    verdict = _verify_consolidated_tree(str(tmp_path))

    assert [" ".join(command) for command, _cwd, _env in calls] == [LINT_STEP]
    assert (verdict.test_mode, verdict.test_seconds) == ("", None)
    assert verdict.reported_test_run() == {}


@pytest.mark.parametrize(
    ("measurement", "reported"),
    [
        (
            TestMeasurement(1.0, 3, 0, 0, 0, None, "", mode="targeted", seconds=2.5),
            {"test_mode": "targeted", "test_seconds": 2.5},
        ),
        (
            TestMeasurement(0.5, 1, 1, 0, 1, None, "tail", mode="targeted", seconds=4.0),
            {"test_mode": "targeted", "test_seconds": 4.0},
        ),
        (
            TestMeasurement(None, None, None, None, 0, "no targeted tests", "", mode="targeted", seconds=0.0),
            {"test_mode": "targeted", "test_seconds": 0.0, "test_run_error": "tests not measured"},
        ),
    ],
)
def test_a_targeted_verification_copies_the_mode_and_the_seconds_of_its_measurement(
    tmp_path: Path,
    recorded_calls: Callable[[dict[str, int]], list[tuple[Any, ...]]],
    measurement: TestMeasurement,
    reported: dict[str, Any],
) -> None:
    recorded_calls({})

    verdict = _verify_targeted_tree(lambda _tree: measurement, str(tmp_path))

    assert (verdict.test_mode, verdict.test_seconds) == (measurement.mode, measurement.seconds)
    assert verdict.reported_test_run() == reported


def test_the_consolidated_tree_run_is_logged_once_with_the_iteration_of_the_pass(tmp_path: Path) -> None:
    _repo, base_sha = _init_git_repo(tmp_path)
    measured = _ConsolidatedTreeVerdict(True, True, test_mode="full", test_seconds=7.25)
    coordinator = _streaming_coordinator(tmp_path, base_sha, lambda _tree: measured, [])

    coordinator.run(_failing_status())

    test_run_lines = [line.split("] ", 1)[1] for line in coordinator._cfg.context.logs if "Test run:" in line]
    assert test_run_lines == [
        "[Review Loop] Test run: iteration 1, source consolidated_tree, test_mode=full, test_seconds=7.250."
    ]


FAILING_SUITE_OUTPUT = (
    "FAILED tests/test_app.py::test_a - AssertionError: assert 1 == 2\n"
    "ERROR tests/test_app.py::test_b\n"
    "=== 1 failed, 1 error in 0.10s ===\n"
)
UNNAMED_FAILURE_OUTPUT = "Timeout: the test run was killed\n"
PASSING_SUITE_OUTPUT = "=== 2 passed in 0.10s ===\n"


@pytest.fixture
def scripted_suite(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    def install(*suite_runs: tuple[int, str]) -> None:
        remaining = list(suite_runs)

        def runner(args: Any, cwd: str, env: Any) -> subprocess.CompletedProcess[str]:
            if " ".join(args) != TEST_STEP:
                return subprocess.CompletedProcess(list(args), 0, stdout="", stderr="")
            returncode, stdout = remaining.pop(0)
            return subprocess.CompletedProcess(list(args), returncode, stdout=stdout, stderr="")

        monkeypatch.setattr(consolidated_verification, "_runner", runner)

    forget_test_runs()
    yield install
    forget_test_runs()


def test_a_failing_full_suite_records_its_failed_tests_without_changing_the_verdict(
    tmp_path: Path, scripted_suite: Callable[..., None]
) -> None:
    scripted_suite((1, FAILING_SUITE_OUTPUT))

    verdict = _verify_consolidated_tree(str(tmp_path))

    assert last_failed_tests() == FailedTests(("tests/test_app.py::test_a", "tests/test_app.py::test_b"), omitted=0)
    assert verdict == _ConsolidatedTreeVerdict(False, False, TEST_STEP, bounded_output_tail(FAILING_SUITE_OUTPUT))


def test_a_failing_full_suite_whose_output_names_no_test_says_so(
    tmp_path: Path, scripted_suite: Callable[..., None]
) -> None:
    scripted_suite((1, UNNAMED_FAILURE_OUTPUT))

    verdict = _verify_consolidated_tree(str(tmp_path))

    recorded = last_failed_tests()
    assert recorded is not None and recorded.names == ()
    assert recorded.log_text() == NO_TEST_NAME_FOUND
    assert recorded.record() == {"names": [], "omitted": 0, "no_test_name_found": True}
    assert verdict.tests_passed is False


def test_a_passing_full_suite_clears_the_names_of_an_earlier_failing_one(
    tmp_path: Path, scripted_suite: Callable[..., None]
) -> None:
    scripted_suite((1, FAILING_SUITE_OUTPUT), (0, PASSING_SUITE_OUTPUT))

    _verify_consolidated_tree(str(tmp_path))
    verdict = _verify_consolidated_tree(str(tmp_path))

    assert last_failed_tests() is None
    assert verdict.tests_passed is True


def test_a_token_in_a_failed_test_id_of_the_full_suite_is_redacted(
    tmp_path: Path, scripted_suite: Callable[..., None]
) -> None:
    scripted_suite((1, f"FAILED tests/test_app.py::test_token[{SECRET}] - AssertionError\n"))

    _verify_consolidated_tree(str(tmp_path))

    recorded = last_failed_tests()
    assert recorded is not None and len(recorded.names) == 1
    assert SECRET not in recorded.names[0] and recorded.names[0].startswith("tests/test_app.py::test_token[")


def test_a_lint_failure_leaves_the_recorded_names_as_they_were(
    tmp_path: Path, scripted_suite: Callable[..., None], recorded_calls: Callable[[dict[str, int]], list[Any]]
) -> None:
    earlier = FailedTests(("tests/test_app.py::test_earlier",))
    record_suite_run(SuiteRun(KIND_LOCAL, "tip", "tip", False, earlier.names))
    calls = recorded_calls({LINT_STEP: 1})

    verdict = _verify_consolidated_tree(str(tmp_path))

    assert [" ".join(command) for command, _cwd, _env in calls] == [LINT_STEP]
    assert last_failed_tests() == earlier
    assert verdict.step == LINT_STEP


def test_a_passing_full_suite_of_another_tree_keeps_the_names_of_a_failing_local_run(
    tmp_path: Path, scripted_suite: Callable[..., None]
) -> None:
    local_run = FailedTests(("tests/test_app.py::test_local",))
    record_suite_run(SuiteRun(KIND_LOCAL, "tip", "tip", False, local_run.names))
    scripted_suite((0, PASSING_SUITE_OUTPUT))

    verdict = _verify_consolidated_tree(str(tmp_path / "consolidated"))

    assert verdict.tests_passed is True
    assert last_failed_tests() == local_run


PAIR_TEST_FILE = "tests/test_pair.py"
PAIR_FILES = {
    "one.py": "OK = True\n",
    "two.py": "OK = True\n",
    "red.py": "OK = True\n",
    PAIR_TEST_FILE: (
        "import one\nimport two\nimport red\n\n"
        "def test_one():\n    assert one.OK\n\n"
        "def test_two():\n    assert two.OK\n\n"
        "def test_red():\n    assert red.OK\n\n"
        "def test_not_both():\n    assert one.OK or two.OK\n"
    ),
}
BREAKS_ONE = ("one.py", "OK = False\n")
BREAKS_TWO = ("two.py", "OK = False\n")
REPAIRS_RED = ("red.py", "OK = True\n")


def _halted_payload(context: FlowContext) -> dict[str, Any]:
    halted = StageResult(FlowStage.REVIEW, StageStatus.HALTED_FOR_HUMAN, payload={"reason": "review"})
    _attach_failed_tests(context, FlowStage.REVIEW, halted)
    return halted.payload


@pytest.fixture
def merged_buildup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[dict[str, str], dict[str, tuple[str, str]]], tuple[ResolverOutcome, FlowContext]]]:
    def run(files: dict[str, str], edits: dict[str, tuple[str, str]]) -> tuple[ResolverOutcome, FlowContext]:
        repo, base_sha = _init_real_repo(tmp_path, monkeypatch, files)
        specs = [(finding_id, path) for finding_id, (path, _content) in edits.items()]
        outcome, coordinator = _run_e2e_streaming(repo, base_sha, edits, specs)
        return outcome, coordinator._cfg.context

    forget_test_runs()
    yield run
    forget_test_runs()


def test_a_buildup_in_which_every_fix_fails_halts_with_the_names_of_the_consolidated_tree(merged_buildup) -> None:
    outcome, context = merged_buildup(PAIR_FILES, {"F1": BREAKS_ONE, "F2": BREAKS_TWO})

    payload = _halted_payload(context)

    assert outcome.pushed is False
    failed = [f"{PAIR_TEST_FILE}::{name}" for name in ("test_one", "test_two", "test_not_both")]
    assert payload["failed_tests"] == {"names": failed, "omitted": 0}
    assert any(line.endswith(f"halted: failed tests: {', '.join(failed)}") for line in context.logs)


def test_a_buildup_that_lands_a_part_of_the_fixes_leaves_no_names_to_a_later_halt(merged_buildup) -> None:
    good_fix = ("two.py", "OK = True\nMORE = 1\n")

    outcome, context = merged_buildup(PAIR_FILES, {"F1": BREAKS_ONE, "F2": good_fix})

    assert outcome.pushed is True
    assert last_failed_tests() == FailedTests((f"{PAIR_TEST_FILE}::test_one",))
    assert "failed_tests" not in _halted_payload(context)


def test_a_failing_base_tree_of_a_buildup_gives_no_names_to_a_later_halt(merged_buildup) -> None:
    red_base = {**PAIR_FILES, "red.py": "OK = False\n"}

    outcome, context = merged_buildup(red_base, {"F1": BREAKS_ONE, "F2": REPAIRS_RED})

    assert outcome.pushed is True
    assert last_failed_tests() == FailedTests((f"{PAIR_TEST_FILE}::test_one",))
    assert "failed_tests" not in _halted_payload(context)
