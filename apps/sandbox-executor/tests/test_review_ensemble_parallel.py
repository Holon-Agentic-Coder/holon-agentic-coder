from __future__ import annotations

import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.review_loop import main as review_loop_main
from sandbox_executor.entrypoint.review_loop_args import build_parser
from sandbox_executor.flow import run_review_loop
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewRequest,
    build_reviewer_prompt,
    decide_consensus,
    render_review_trailer,
    reviewer_report_rel,
    run_ensemble,
)
from sandbox_executor.review_ensemble_parallel import (
    DEFAULT_REVIEWER_CONCURRENCY,
    bind_reviewer_concurrency,
    dispatch_reviewers_concurrent,
    reviewer_prompt_suffix,
    shared_prompt_prefix,
    validate_reviewer_concurrency,
)
from sandbox_executor.review_target import ReviewTarget

from tests.review_fakes import clean_reviewer, commit_reviewed_repo, install_fake_reviewers
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

TEMPLATE_PATH = Path(__file__).resolve().parents[3] / "holon-config" / "prompts" / "review_loop.template.md"
ENTRYPOINT = "sandbox_executor.entrypoint.review_loop"
CLEAN = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts())


def make_request(repo_dir: Path, iteration: int = 1) -> ReviewRequest:
    return ReviewRequest(
        str(repo_dir),
        "abc1234",
        "main",
        "Ship the KV-cache prefix",
        "Bodies agree.",
        "diff --git a/a.py b/a.py\n+x = 1\n",
        iteration,
    )


def completed(index: int, agent: str, model: str, iteration: int, elapsed: float | None = None) -> ReviewerResult:
    result = ReviewerResult.completed(
        index, agent, model, reviewer_report_rel(iteration, index), render_review_trailer(CLEAN), CLEAN
    )
    return replace(result, elapsed_seconds=elapsed)


class _TimingReviewer:
    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.calls: list[int] = []
        self._active = 0
        self._peak = 0
        self._lock = threading.Lock()

    def __call__(self, request: ReviewRequest, index: int, agent: str, model: str, **seams: Any) -> ReviewerResult:
        with self._lock:
            self.calls.append(index)
            self._active += 1
            self._peak = max(self._peak, self._active)
        started = time.monotonic()
        time.sleep(self.delay)
        elapsed = round(time.monotonic() - started, 3)
        with self._lock:
            self._active -= 1
        return completed(index, agent, model, request.iteration, elapsed)

    @property
    def peak_active(self) -> int:
        return self._peak


class _BarrierReviewer:
    def __init__(self, parties: int) -> None:
        self._barrier = threading.Barrier(parties)
        self._lock = threading.Lock()
        self._active = 0
        self._peak = 0

    def __call__(self, request: ReviewRequest, index: int, agent: str, model: str, **seams: Any) -> ReviewerResult:
        with self._lock:
            self._active += 1
            self._peak = max(self._peak, self._active)
        try:
            self._barrier.wait(timeout=10)
        finally:
            with self._lock:
                self._active -= 1
        return completed(index, agent, model, request.iteration, 0.0)

    @property
    def peak_active(self) -> int:
        return self._peak


class _RecordingEnsemble:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, request: ReviewRequest, *, agent: str, model: str, size: int, **kwargs: Any
    ) -> list[ReviewerResult]:
        self.calls.append({"size": size, "concurrency": kwargs.get("concurrency", 1)})
        return [clean_reviewer(index, agent, model) for index in range(1, size + 1)]


class _LoopSpy:
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        self.kwargs: list[dict[str, Any]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.kwargs.append(kwargs)
        return self.result


def test_default_reviewer_concurrency_is_serial() -> None:
    assert DEFAULT_REVIEWER_CONCURRENCY == 1


def test_validate_reviewer_concurrency_accepts_positive_integers() -> None:
    assert validate_reviewer_concurrency(1) == 1
    assert validate_reviewer_concurrency(8) == 8


@pytest.mark.parametrize("value", [0, -1, True, False, 2.5, "3", None])
def test_validate_reviewer_concurrency_rejects_everything_but_positive_integers(value: Any) -> None:
    with pytest.raises(ValueError):
        validate_reviewer_concurrency(value)


def test_bind_returns_the_same_callable_when_serial() -> None:
    def ensemble(request: ReviewRequest, **kwargs: Any) -> list[ReviewerResult]:
        return []

    assert bind_reviewer_concurrency(ensemble, 1) is ensemble
    assert bind_reviewer_concurrency(ensemble, 0) is ensemble
    assert bind_reviewer_concurrency(ensemble, -2) is ensemble


def test_bind_forwards_the_concurrency_when_parallel() -> None:
    seen: list[int] = []

    def ensemble(request: ReviewRequest, *, concurrency: int = 1) -> list[ReviewerResult]:
        seen.append(concurrency)
        return []

    bind_reviewer_concurrency(ensemble, 3)(make_request(Path(".")))
    assert seen == [3]


def test_all_three_reviewer_prompts_share_a_byte_for_byte_prefix(tmp_path: Path) -> None:
    request = make_request(tmp_path)
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    rels = [reviewer_report_rel(1, index) for index in (1, 2, 3)]
    prompts = [build_reviewer_prompt(template, request, rel) for rel in rels]
    suffixes = [reviewer_prompt_suffix(rel) for rel in rels]
    for prompt, suffix in zip(prompts, suffixes, strict=True):
        assert prompt.endswith(suffix)
    bodies = [prompt[: -len(suffix)] for prompt, suffix in zip(prompts, suffixes, strict=True)]
    assert bodies[0] == bodies[1] == bodies[2]
    assert request.diff_text in bodies[0]
    assert "REVIEWER TURN CONTRACT" in bodies[0]
    for rel in rels:
        assert rel not in bodies[0]


def test_shared_prompt_prefix_carries_template_diff_and_contract(tmp_path: Path) -> None:
    request = make_request(tmp_path)
    prefix = shared_prompt_prefix("Review {target}.", request, "SHARED CONTRACT RULES")
    assert prefix.startswith("Review abc1234.")
    assert request.diff_text in prefix
    assert prefix.endswith("SHARED CONTRACT RULES")


def test_reviewer_prompt_suffix_names_only_the_report_path() -> None:
    suffix = reviewer_prompt_suffix("tmp/review/iter-1/reviewer-2/report.md")
    assert suffix.endswith("`tmp/review/iter-1/reviewer-2/report.md`.")


def test_dispatch_serial_runs_in_index_order_without_overlap() -> None:
    active = 0
    peak = 0
    seen: list[int] = []
    lock = threading.Lock()

    def runner(index: int) -> int:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        seen.append(index)
        return index

    assert dispatch_reviewers_concurrent([3, 1, 2], runner, concurrency=1) == [1, 2, 3]
    assert seen == [1, 2, 3]
    assert peak == 1


def test_dispatch_concurrent_overlaps_reviewer_work() -> None:
    barrier = threading.Barrier(3)

    def runner(index: int) -> int:
        # why: only a concurrent dispatch lets all three reach the barrier, so a serial run breaks it outright.
        barrier.wait(timeout=5)
        return index * 10

    assert dispatch_reviewers_concurrent([3, 1, 2], runner, concurrency=3) == [10, 20, 30]


def test_dispatch_concurrent_runs_every_slot_even_when_one_fails() -> None:
    ran: list[int] = []
    lock = threading.Lock()

    def runner(index: int) -> int:
        with lock:
            ran.append(index)
        if index == 2:
            raise RuntimeError("reviewer exploded")
        return index

    with pytest.raises(RuntimeError):
        dispatch_reviewers_concurrent([1, 2, 3], runner, concurrency=3)
    assert sorted(ran) == [1, 2, 3]


def test_default_ensemble_dispatch_stays_serial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reviewer = _TimingReviewer(0.02)
    monkeypatch.setattr("sandbox_executor.review_ensemble.run_reviewer", reviewer)
    run_ensemble(make_request(tmp_path), agent="claude-agent", model="model-x", size=3)
    assert reviewer.calls == [1, 2, 3]
    assert reviewer.peak_active == 1


def test_concurrent_ensemble_overlaps_reviewer_slots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reviewer = _TimingReviewer(0.1)
    monkeypatch.setattr("sandbox_executor.review_ensemble.run_reviewer", reviewer)
    request = replace(make_request(tmp_path), head_sha=commit_reviewed_repo(tmp_path))
    results = run_ensemble(request, agent="claude-agent", model="model-x", size=3, concurrency=3)
    assert reviewer.peak_active >= 2
    assert [result.index for result in results] == [1, 2, 3]


def test_concurrent_ensemble_overlaps_reviewer_slots_and_keeps_consensus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = replace(make_request(tmp_path), head_sha=commit_reviewed_repo(tmp_path))
    # why: the barrier only releases once all three slots run at once, so the test needs no wall-clock ratio.
    reviewer = _BarrierReviewer(3)
    monkeypatch.setattr("sandbox_executor.review_ensemble.run_reviewer", reviewer)
    results = run_ensemble(request, agent="claude-agent", model="model-x", size=3, concurrency=3)
    assert reviewer.peak_active == 3
    assert [result.index for result in results] == [1, 2, 3]
    assert all(result.status is ReviewerStatus.COMPLETED for result in results)
    assert all(result.verdict is ReviewerVerdict.APPROVED for result in results)
    assert all(result.copy_seconds is not None and result.copy_seconds >= 0.0 for result in results)
    assert decide_consensus(results, 3, True, True) is ConsensusVerdict.APPROVED


def test_concurrent_ensemble_serializes_copy_creation_while_turns_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor import review_ensemble_copy

    request = replace(make_request(tmp_path), head_sha=commit_reviewed_repo(tmp_path))
    real_create = review_ensemble_copy._create_copy_once
    state_lock = threading.Lock()
    copy_active = 0
    copy_peak = 0

    def tracked_create(source: str, req: ReviewRequest, tree: str, timeout: int, git: Any) -> int:
        nonlocal copy_active, copy_peak
        with state_lock:
            copy_active += 1
            copy_peak = max(copy_peak, copy_active)
        time.sleep(0.03)
        try:
            return real_create(source, req, tree, timeout, git)
        finally:
            with state_lock:
                copy_active -= 1

    monkeypatch.setattr(review_ensemble_copy, "_create_copy_once", tracked_create)
    reviewer = _BarrierReviewer(3)
    monkeypatch.setattr("sandbox_executor.review_ensemble.run_reviewer", reviewer)
    results = run_ensemble(request, agent="claude-agent", model="model-x", size=3, concurrency=3)
    assert copy_peak == 1
    assert reviewer.peak_active == 3
    assert all(result.copy_seconds is not None and result.copy_seconds >= 0.0 for result in results)


def test_concurrent_ensemble_logs_copy_seconds_on_completion_and_isolation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from sandbox_executor import review_ensemble_isolation
    from sandbox_executor.budgets import Budgets, StageTimer, TurnBudgets
    from sandbox_executor.turns import TurnResult

    request = replace(make_request(tmp_path), head_sha=commit_reviewed_repo(tmp_path))

    class _CleanRunner:
        def build_cmd(self, model_name: str, prompt_file: str, intent_file: str, full_prompt: str) -> list[str]:
            return ["fake-agent", full_prompt]

        def cleanup_ephemeral_credentials(self) -> None:
            return None

    def clean_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
        Path(kwargs["watch_path"]).write_text(f"# Review\n\nOk.\n\n{render_review_trailer(CLEAN)}\n", encoding="utf-8")
        return TurnResult(returncode=0)

    run_seams: dict[str, Any] = {
        "template_text": TEMPLATE_PATH.read_text(encoding="utf-8"),
        "turn_runner": clean_turn,
        "runner_factory": lambda _agent: _CleanRunner(),
        "budgets": Budgets(turn=TurnBudgets(turn_seconds=3600.0, stall_seconds=0.0)),
        "stage_timer": StageTimer("review", 3600.0),
    }

    with caplog.at_level(logging.INFO, logger="sandbox_executor.review_ensemble"):
        results = run_ensemble(request, agent="claude-agent", model="model-x", size=2, concurrency=2, **run_seams)

    assert all(result.status is ReviewerStatus.COMPLETED and result.copy_seconds is not None for result in results)
    completed_msgs = [
        record.getMessage()
        for record in caplog.records
        if record.name == "sandbox_executor.review_ensemble" and "COMPLETED" in record.getMessage()
    ]
    assert len(completed_msgs) == 2
    for result in results:
        assert any(
            f"Reviewer {result.index} (claude-agent) COMPLETED" in msg and f", copy {result.copy_seconds:.3f}s:" in msg
            for msg in completed_msgs
        )

    caplog.clear()

    def failing_copy(*_args: Any, **_kwargs: Any) -> float:
        raise TimeoutError("copy timed out after 3 attempts: git fetch")

    monkeypatch.setattr(review_ensemble_isolation, "prepare_reviewer_copy", failing_copy)
    with caplog.at_level(logging.INFO, logger="sandbox_executor.review_ensemble"):
        failed_results = run_ensemble(
            request, agent="claude-agent", model="model-x", size=2, concurrency=2, **run_seams
        )

    assert all(result.status is ReviewerStatus.FAILED and result.copy_seconds is not None for result in failed_results)
    failed_msgs = [
        record.getMessage()
        for record in caplog.records
        if record.name == "sandbox_executor.review_ensemble" and "FAILED" in record.getMessage()
    ]
    assert len(failed_msgs) == 2
    for result in failed_results:
        assert any(
            f"Reviewer {result.index} (claude-agent) FAILED, copy {result.copy_seconds:.3f}s:" in msg
            for msg in failed_msgs
        )


def test_serial_mode_keeps_scratch_isolation_between_reviewers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = make_request(tmp_path)
    iteration_dir = tmp_path / "tmp" / "review" / "iter-1"
    observed: list[list[str]] = []

    def fake(request_arg: ReviewRequest, index: int, agent: str, model: str, **seams: Any) -> ReviewerResult:
        scratch = iteration_dir / f"reviewer-{index}"
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / "report.md").write_text("# Report\n", encoding="utf-8")
        observed.append(sorted(path.name for path in iteration_dir.iterdir()))
        return completed(index, agent, model, request_arg.iteration)

    monkeypatch.setattr("sandbox_executor.review_ensemble.run_reviewer", fake)
    run_ensemble(request, agent="claude-agent", model="model-x", size=3)
    assert observed == [["reviewer-1"], ["reviewer-2"], ["reviewer-3"]]


def test_concurrent_ensemble_records_a_crashing_reviewer_and_keeps_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = replace(make_request(tmp_path), head_sha=commit_reviewed_repo(tmp_path))

    def fake(request_arg: ReviewRequest, index: int, agent: str, model: str, **seams: Any) -> ReviewerResult:
        if index == 2:
            raise RuntimeError("reviewer exploded")
        return completed(index, agent, model, request_arg.iteration)

    monkeypatch.setattr("sandbox_executor.review_ensemble.run_reviewer", fake)
    results = run_ensemble(request, agent="claude-agent", model="model-x", size=3, concurrency=3)
    by_index = {result.index: result for result in results}
    assert by_index[2].status is ReviewerStatus.FAILED
    assert by_index[2].failure_reason is not None and "RuntimeError" in by_index[2].failure_reason
    assert by_index[1].status is ReviewerStatus.COMPLETED
    assert by_index[3].status is ReviewerStatus.COMPLETED


class _ContainerDied(BaseException):
    pass


def test_a_concurrent_pass_that_dies_keeps_every_finished_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = replace(make_request(tmp_path), head_sha=commit_reviewed_repo(tmp_path))

    def run_pass(iteration: int, *, in_flight: list[int], finishing: int) -> list[ReviewerResult]:
        everyone_started = threading.Barrier(len(in_flight))
        dispatched: list[int] = []

        def fake(request_arg: ReviewRequest, index: int, agent: str, model: str, **seams: Any) -> ReviewerResult:
            dispatched.append(index)
            everyone_started.wait(timeout=30)
            if index != finishing:
                raise _ContainerDied
            return completed(index, agent, model, request_arg.iteration)

        monkeypatch.setattr("sandbox_executor.review_ensemble.run_reviewer", fake)
        try:
            return run_ensemble(
                replace(request, iteration=iteration), agent="claude-agent", model="model-x", size=3, concurrency=3
            )
        finally:
            assert sorted(dispatched) == in_flight

    with pytest.raises(_ContainerDied):
        run_pass(1, in_flight=[1, 2, 3], finishing=2)
    with pytest.raises(_ContainerDied):
        run_pass(2, in_flight=[1, 3], finishing=3)
    results = run_pass(2, in_flight=[1], finishing=1)

    assert [result.index for result in results] == [1, 2, 3]
    assert all(result.status is ReviewerStatus.COMPLETED for result in results)


def test_cli_defaults_reviewer_concurrency_to_serial() -> None:
    assert build_parser().parse_args(["some/branch"]).reviewer_concurrency == 1


def test_cli_parses_an_explicit_reviewer_concurrency() -> None:
    args = build_parser().parse_args(["some/branch", "--reviewer-concurrency", "3"])
    assert args.reviewer_concurrency == 3


def test_main_rejects_a_zero_reviewer_concurrency(tmp_path: Path) -> None:
    argv = ["review_loop", EXEC_TARGET, f"--target-worktree={tmp_path}", "--reviewer-concurrency=0"]
    with pytest.MonkeyPatch.context() as mp, pytest.raises(SystemExit) as exit_info:
        mp.setattr(sys, "argv", argv)
        review_loop_main()
    assert exit_info.value.code == 2


def test_entrypoint_forwards_reviewer_concurrency_into_the_review_loop(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha="a" * 40)
    loop_spy = _LoopSpy({"consensus": {"approved": False, "iterations": 1}})
    argv = [
        "review_loop",
        EXEC_TARGET,
        "fake-agent",
        "fake-model",
        f"--target-worktree={tmp_path}",
        "--dry-run",
        "--reviewer-concurrency=3",
    ]
    with pytest.MonkeyPatch.context() as mp, pytest.raises(SystemExit):
        mp.setattr(sys, "argv", argv)
        mp.setattr("sandbox_executor.entrypoint.review_loop_prepare._prepare_workspace", lambda *_a, **_kw: target)
        mp.setattr(f"{ENTRYPOINT}.check_and_resolve_stage_conflicts", lambda **_kw: None)
        mp.setattr(f"{ENTRYPOINT}.run_cmd", lambda *a, **kw: SimpleNamespace(returncode=1, stdout="", stderr=""))
        mp.setattr(f"{ENTRYPOINT}.run_review_loop", loop_spy)
        review_loop_main()
    assert loop_spy.kwargs[-1]["reviewer_concurrency"] == 3


def test_iteration_forwards_concurrency_through_the_ensemble_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ensemble = _RecordingEnsemble()
    install_fake_reviewers(monkeypatch, ensemble)
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1, ensemble_size=3, reviewer_concurrency=3)
    assert [call["concurrency"] for call in ensemble.calls] == [3]


def test_iteration_forwards_concurrency_through_the_provided_ensemble_fn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    ensemble = _RecordingEnsemble()
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=1, ensemble_size=3, run_ensemble_fn=ensemble, reviewer_concurrency=2
        )
    assert [call["concurrency"] for call in ensemble.calls] == [2]


def test_iteration_without_a_concurrency_option_keeps_the_serial_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    ensemble = _RecordingEnsemble()
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1, ensemble_size=3, run_ensemble_fn=ensemble)
    assert [call["concurrency"] for call in ensemble.calls] == [1]
