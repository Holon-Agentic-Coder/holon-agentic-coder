from __future__ import annotations

import contextlib
import subprocess
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.review_loop_prepare import ReviewPreparationError, _validate_mounted_workspace, run_cmd
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import consolidated_verification, loop_iteration
from sandbox_executor.flow.review.ci_failure_routing import FailedRun
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.ci_noise_rerun import _note_noise_rerun, defect_check_names
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_dispatch import _StreamingConfig, _StreamingCoordinator
from sandbox_executor.resolver_result import PREPARATION_FAILED
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget, resolve_review_target

from tests.flow.review.test_acceptance_check import (
    CRITERIA,
    LoopSetup,
    RecordingResolver,
    ScriptedCheck,
    run_loop,
    verdicts_reply,
)
from tests.process_helpers import checked_git
from tests.review_flow_repo import append_row, flow_worktree_copy

BRANCH = "I-1-x/P-2-y/E-3-z/_"
LEDGER = "holon-knowledge/ledger/pending/executions/I-1-x.jsonl"


FINDING = FindingRow(
    id="R1-F1", severity="important", path="app.py", line=1, reviewers=(), summary="wrong value", recommendation="fix"
)
REFUSAL = ResolverOutcome(head_sha="a" * 40, error=f"{PREPARATION_FAILED} (validate): the worktree is out of date")


def _ci_status(*buckets: str) -> dict[str, Any]:
    checks = [{"name": f"check-{i}", "bucket": bucket, "state": bucket.upper()} for i, bucket in enumerate(buckets)]
    counts = {"failed": buckets.count("fail"), "pending": buckets.count("pending"), "passed": buckets.count("pass")}
    return {"source": "github_cli", "total": len(checks), "checks": checks, **counts}


def _append(worktree: Path, name: str, line: str) -> None:
    path = worktree / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


def _commit(worktree: Path, name: str, line: str) -> str:
    _append(worktree, name, line)
    checked_git(worktree, "add", "--", name)
    checked_git(worktree, "commit", "-qm", f"change {name}")
    return checked_git(worktree, "rev-parse", "HEAD")


@pytest.fixture
def flow(tmp_path: Path) -> Path:
    origin, main, work = tmp_path / "origin.git", tmp_path / "main", tmp_path / "flow"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], capture_output=True, check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], capture_output=True, check=True)
    checked_git(main, "remote", "add", "origin", str(origin))
    _commit(main, "app.py", "VALUE = 1")
    checked_git(main, "worktree", "add", "-q", "-b", BRANCH, str(work))
    _commit(work, LEDGER, '{"row": 1}')
    checked_git(work, "push", "-q", "origin", BRANCH)
    return work


def _container_run_cmd(
    args: list[str], cwd: str | None = None, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    if args[:3] == ["git", "config", "--global"]:
        return subprocess.CompletedProcess(args, 0, "", "")
    return run_cmd(args, cwd=cwd, env=env, check=check)


class _ContainerResolver:
    def __init__(self, fixes_from_round: int = 1) -> None:
        self.fixes_from_round = fixes_from_round
        self.started: list[int] = []
        self.refusals: list[tuple[str, str]] = []

    def __call__(
        self, *, target: ReviewTarget, iteration: int, findings: list[FindingRow], worktree: str, **_kwargs: Any
    ) -> ResolverOutcome:
        mounted = ReviewTarget(raw=BRANCH, head_branch=BRANCH, head_sha="")
        try:
            _validate_mounted_workspace(worktree, mounted, _container_run_cmd)
        except ReviewPreparationError as exc:
            self.refusals.append((worktree, str(exc)))
            return ResolverOutcome(head_sha=target.head_sha, error=f"{PREPARATION_FAILED} ({exc.stage}): {exc}")
        self.started.append(iteration)
        if iteration >= self.fixes_from_round and findings[0].path == "app.py":
            _append(Path(worktree), "app.py", f"FIXED_IN_ROUND = {iteration}")
        return ResolverOutcome(head_sha=target.head_sha, tests_passed=True, test_summary="ok")


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.sleeps.append(seconds)


def _ci_inputs(
    repo_dir: Path, probe: Callable[[], dict[str, Any]], clock: _Clock, interval: float = 5.0
) -> CiInspectionInputs:
    return CiInspectionInputs(
        repo_dir=str(repo_dir),
        review_target=BRANCH,
        proxy_env={},
        github=None,
        test_gate=None,
        ci_policy=CiWaitPolicy(180.0, interval, clock=clock.clock, sleep=clock.sleep),
        probe_ci=probe,
        wait_registration=lambda *_args, **_kwargs: None,
        pr_allowed=True,
        ci_registration_timeout=None,
        ci_poll_interval=interval,
        clock=clock.clock,
        sleep=clock.sleep,
        detail_lookup=lambda _check: None,
        log_lookup=lambda _check: "",
    )


def _resumed_loop(flow: Path, resolver: _ContainerResolver) -> tuple[SimpleNamespace, _ReviewLoopState]:
    settled, moves = _ci_status("fail", "pass"), list[tuple[str, str]]()
    rt = SimpleNamespace(
        context=FlowContext(repo_dir=str(flow), execution_branch=BRANCH, agent="a", model="m", token_reduce=False),
        repo_dir=str(flow),
        review_target=BRANCH,
        target_branch="main",
        proxy_env={},
        github=None,
        resolver_enabled=True,
        effective_dry_run=False,
        ci_seams=_ci_inputs(flow, lambda: settled, _Clock()),
        run_resolver_fn=resolver,
        test_gate=SimpleNamespace(moves=moves, advance_ledger_head=lambda old, new: moves.append((old, new))),
        recorder=SimpleNamespace(record=lambda *_args: 0),
        counted_passes=0,
    )
    state = _ReviewLoopState.create(1, 5, False, review_target=BRANCH)
    state.resolved_target = resolve_review_target(str(flow), BRANCH)
    return rt, state


def _run_rounds(
    monkeypatch: pytest.MonkeyPatch,
    rt: Any,
    state: _ReviewLoopState,
    rounds: int,
    ci_status: dict[str, Any] | None = None,
) -> None:
    def inspect(_rt: Any, loop_state: _ReviewLoopState, *_rest: Any) -> bool:
        loop_state.last_ci_status = ci_status or _ci_status("fail", "pending")
        _append(Path(rt.repo_dir), LEDGER, f'{{"round": {loop_state.iteration}}}')
        return False

    adjudication = SimpleNamespace(actionable=[FINDING])
    replaced: dict[str, Callable[..., Any]] = {
        "check_pr_mergeability": lambda *_a, **_k: {},
        "_can_continue_review_loop": lambda _counted, loop_state: loop_state.iteration < rounds,
        "_attributed_iteration": lambda *_a: contextlib.nullcontext(),
        "_recording_gate_runs": lambda *_a: contextlib.nullcontext(),
        "_sync_and_review_iteration": lambda *_a: (adjudication, True, (False, None)),
        "_handle_all_stall_round": lambda *_a: False,
        "_inspect_ci_and_record_gates": inspect,
        "_record_reused_pass_count": lambda *_a: None,
        "_record_iteration_ledger": lambda *_a: False,
        "_evaluate_loop_exit": lambda *_a: SimpleNamespace(should_break=False),
        "_begin_turn": lambda *_a: False,
    }
    for name, replacement in replaced.items():
        monkeypatch.setattr(loop_iteration, name, replacement)
    passed = subprocess.CompletedProcess[str]([], 0, "", "")
    monkeypatch.setattr(consolidated_verification, "_runner", lambda *_a, **_k: passed)
    loop_iteration._run_iteration_loop(rt, state)


def test_a_streamed_resolver_starts_and_lands_while_the_tip_is_ledger_commits_ahead(
    flow: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed_head = checked_git(flow, "rev-parse", "HEAD")
    unpushed_exit_commit = _commit(flow, LEDGER, '{"row": "stage 4 exit, kept local"}')
    resolver = _ContainerResolver(fixes_from_round=2)
    rt, state = _resumed_loop(flow, resolver)
    assert state.reviewed_head_sha == pushed_head != unpushed_exit_commit

    _run_rounds(monkeypatch, rt, state, rounds=2)

    assert resolver.refusals == []
    assert sorted(set(resolver.started)) == [1, 2]
    assert (flow / "app.py").read_text(encoding="utf-8") == "VALUE = 1\nFIXED_IN_ROUND = 2\n"
    tip = checked_git(flow, "rev-parse", BRANCH)
    assert state.reviewed_head_sha == tip == checked_git(flow, "ls-remote", "origin", BRANCH).split()[0]
    assert checked_git(flow, "diff", "--name-only", f"{tip}~1", tip) == "app.py"


def test_the_review_head_catches_up_when_the_ledger_commit_was_made_on_an_older_ledger_commit(
    flow: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(flow, LEDGER, '{"row": "stage 4 exit, kept local"}')
    rt, state = _resumed_loop(flow, _ContainerResolver())
    resolved_head = state.reviewed_head_sha
    state.prev_head_sha = str(resolved_head)
    monkeypatch.setattr(loop_iteration, "check_pr_mergeability", lambda *_a, **_k: {})
    _append(flow, LEDGER, '{"row": "round 1"}')

    loop_iteration._prepare_iteration_head(rt, state)

    tip = checked_git(flow, "rev-parse", BRANCH)
    assert (state.reviewed_head_sha, state.prev_head_sha) == (tip, tip)
    assert (resolved_head, tip) in rt.test_gate.moves


def test_a_tip_that_differs_in_code_still_refuses_the_resolver_and_names_its_worktree(
    flow: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver = _ContainerResolver()
    rt, state = _resumed_loop(flow, resolver)
    reviewed_head = state.reviewed_head_sha
    _commit(flow, "app.py", "VALUE = 2")
    _commit(flow, LEDGER, '{"row": "after the code commit"}')

    _run_rounds(monkeypatch, rt, state, rounds=1)

    assert resolver.started == [] and state.reviewed_head_sha == reviewed_head
    assert resolver.refusals
    for worktree, message in resolver.refusals:
        assert f"the mounted resolver worktree '{Path(worktree).resolve()}'" in message
        assert str(flow.resolve()) not in message
    assert any("Round 1 ends without waiting" in line and "not at the tip" in line for line in rt.context.logs)


def test_an_unmet_criterion_reaches_the_resolver_while_the_tip_is_a_ledger_commit_ahead(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    append_row(work, {"execution_id": "E-stage-4-exit"})
    checked_git(work, "commit", "-qam", "chore(review): record review ledger rows (stage 4 exit)")
    monkeypatch.setattr(
        loop_iteration, "_resolve_reviewed_target", lambda repo, branch: (resolve_review_target(repo, branch), None)
    )
    resolver = RecordingResolver()

    _result, context = run_loop(
        work, ScriptedCheck(verdicts_reply(CRITERIA[0])), LoopSetup(resolver=resolver, max_iterations=2)
    )

    assert resolver.findings, context.logs
    assert CRITERIA[0] in resolver.findings[0][0].summary


def test_a_rerun_noise_check_is_no_defect_while_the_tip_is_a_ledger_commit_ahead(
    flow: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unpushed_exit_commit = _commit(flow, LEDGER, '{"row": "stage 4 exit, kept local"}')
    rt, state = _resumed_loop(flow, _ContainerResolver())
    assert state.reviewed_head_sha != unpushed_exit_commit
    noisy, defect = "check-0", "check-1"
    _note_noise_rerun(rt.context, str(state.reviewed_head_sha), [FailedRun(noisy, "7", "failure")])
    defects_at_the_resolver_step: list[list[str]] = []

    def resolver_step(_rt: Any, loop_state: _ReviewLoopState, *_rest: Any) -> bool:
        head = loop_state.reviewed_head_sha
        defects_at_the_resolver_step.append(defect_check_names(rt.context, head, [noisy, defect]))
        return False

    monkeypatch.setattr(loop_iteration, "_run_resolver_step", resolver_step)
    _run_rounds(monkeypatch, rt, state, rounds=1, ci_status=_ci_status("fail", "fail"))

    assert defects_at_the_resolver_step == [[defect]]


def _coordinator(
    tmp_path: Path, probe: Any, clock: _Clock, resolver: Any, interval: float = 5.0
) -> _StreamingCoordinator:
    target = ReviewTarget(raw=BRANCH, head_branch=BRANCH, head_sha="a" * 40)
    context = FlowContext(repo_dir=str(tmp_path), agent="a", model="m", token_reduce=False)
    inputs = _ci_inputs(tmp_path, probe, clock, interval)
    return _StreamingCoordinator(_StreamingConfig(context, target, 4, inputs, run_resolver_fn=resolver))


def test_a_round_whose_resolvers_are_all_refused_ends_without_another_ci_check(tmp_path: Path) -> None:
    def probe() -> dict[str, Any]:
        raise AssertionError("the round must not wait for another CI check")

    clock = _Clock()
    coordinator = _coordinator(tmp_path, probe, clock, lambda **_kwargs: REFUSAL)

    outcome, settled, *_rest = coordinator.run(
        _ci_status("fail", "pending"), [replace(FINDING, path=f"f{i}.py") for i in range(6)]
    )

    assert clock.sleeps == []
    assert settled["pending"] == 1
    assert outcome.pushed is False and "the worktree is out of date" in outcome.error
    ending = [line for line in coordinator._cfg.context.logs if "Round 4 ends without waiting" in line]
    assert len(ending) == 1 and "all 7 resolver(s)" in ending[0] and "the worktree is out of date" in ending[0]


@pytest.mark.parametrize("other_error", [None, "Resolver container exited with code 1"])
def test_a_round_with_one_started_resolver_keeps_waiting_for_ci(tmp_path: Path, other_error: str | None) -> None:
    def resolver(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        if findings[0].path == "started.py":
            return ResolverOutcome(head_sha="a" * 40, error=other_error)
        return REFUSAL

    clock = _Clock()
    polls = iter([_ci_status("fail", "pending"), _ci_status("fail", "pass")])
    coordinator = _coordinator(tmp_path, lambda: next(polls), clock, resolver)

    _outcome, settled, *_rest = coordinator.run(
        _ci_status("fail", "pending"), [replace(FINDING, path="refused.py"), replace(FINDING, path="started.py")]
    )

    assert settled["pending"] == 0
    assert clock.sleeps == [5.0, 10.0]
    assert not any("ends without waiting" in line for line in coordinator._cfg.context.logs)


def test_a_round_keeps_checking_ci_while_a_started_resolver_still_runs(tmp_path: Path) -> None:
    ci_was_checked = threading.Event()
    checked_while_running: list[bool] = []

    def resolver(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        if findings[0].path == "started.py":
            checked_while_running.append(ci_was_checked.wait(timeout=20.0))
            return ResolverOutcome(head_sha="a" * 40)
        return REFUSAL

    def probe() -> dict[str, Any]:
        ci_was_checked.set()
        return _ci_status("fail", "pass")

    coordinator = _coordinator(tmp_path, probe, _Clock(), resolver, interval=0.01)

    _outcome, settled, *_rest = coordinator.run(
        _ci_status("fail", "pending"), [replace(FINDING, path="refused.py"), replace(FINDING, path="started.py")]
    )

    assert checked_while_running == [True]
    assert settled["pending"] == 0
    assert not any("ends without waiting" in line for line in coordinator._cfg.context.logs)
