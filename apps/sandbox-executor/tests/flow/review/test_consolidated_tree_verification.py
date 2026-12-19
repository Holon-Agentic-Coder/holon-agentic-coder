from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import consolidated_verification
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict, _verify_consolidated_tree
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
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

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


def _verdict(lint_passed: bool, tests_passed: bool, step: str = "", tail: str = "") -> _ConsolidatedTreeVerdict:
    return _ConsolidatedTreeVerdict(lint_passed, tests_passed, step, tail)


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
        tmp_path, base_sha, lambda _tree: _verdict(False, False, LINT_STEP, "boom"), pushes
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
    coordinator = _streaming_coordinator(tmp_path, base_sha, lambda _tree: _verdict(True, True), pushes)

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
        tmp_path, base_sha, lambda _tree: _verdict(False, True, LINT_STEP, "lint"), pushes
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
        return _verdict(True, True)

    request = _ConsolidationRequest(str(repo), "feature/streaming", base_sha, [("alpha", patch)], "consolidate")
    head, applied, error = _consolidate_with_verification(request, verify)

    assert error is None and applied == ("alpha",)
    assert seen[0][0] == "VAL = 2\n"
    assert seen[0][1] == head and head != base_sha
    assert seen[0][2] == base_sha
    assert run_git(["rev-parse", "refs/heads/feature/streaming"], cwd=str(repo)).stdout.strip() == head
