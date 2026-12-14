from __future__ import annotations

import itertools
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets import Budgets, StageTimer, TurnBudgets
from sandbox_executor.entrypoint.review_loop_args import build_parser
from sandbox_executor.review_ensemble import (
    TRAILER_OPEN,
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewFinding,
    ReviewRequest,
    build_reviewer_prompt,
    decide_consensus,
    render_review_trailer,
    reviewer_report_rel,
    run_ensemble,
)
from sandbox_executor.review_ensemble_parallel import (
    DEFAULT_REVIEWER_CONCURRENCY,
    QuotaGate,
    dispatch_reviewers_concurrent,
    reviewer_prompt_suffix,
    shared_prompt_prefix,
    validate_reviewer_concurrency,
)
from sandbox_executor.turns import TurnResult

TEMPLATE_PATH = Path(__file__).resolve().parents[3] / "holon-config" / "prompts" / "review_loop.template.md"
TEMPLATE_TEXT = TEMPLATE_PATH.read_text(encoding="utf-8")
LATENCY_SECONDS = 0.2

CLEAN = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts())
ONE_NIT = ParsedTrailer(
    ReviewerVerdict.CHANGES_REQUESTED,
    ReviewCounts(nit=1),
    (ReviewFinding("nit", "src/app.py", 3, "Rename the helper."),),
)


def report(body: str, parsed: ParsedTrailer) -> str:
    return f"# Review\n\n{body}\n\n{render_review_trailer(parsed)}\n"


def make_request(repo_dir: Path) -> ReviewRequest:
    return ReviewRequest(
        repo_dir=str(repo_dir),
        head_sha="abc1234",
        base_ref="main",
        pr_title="Add greeting",
        pr_body="Prints a greeting.",
        diff_text="diff --git a/src/app.py b/src/app.py\n+print('hi')\n",
        iteration=1,
    )


class FakeRunner:
    def build_cmd(self, model_name: str, prompt_file: str, intent_file: str, full_prompt: str) -> list[str]:
        return ["fake-agent", full_prompt]

    def cleanup_ephemeral_credentials(self) -> None:
        return None


def runner_factory(agent: str) -> FakeRunner:
    return FakeRunner()


class ParallelFakeTurnRunner:
    def __init__(self, repo_dir: Path, latency: float = LATENCY_SECONDS, overlap: int | None = None) -> None:
        self.repo_dir = repo_dir
        self.latency = latency
        self.overlap = overlap
        self._lock = threading.Lock()
        self._barrier: threading.Barrier | None = None
        if overlap is not None:
            self._barrier = threading.Barrier(overlap, timeout=10)
        self.spans: list[tuple[float, float]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> TurnResult:
        assert kwargs["cwd"] == str(self.repo_dir)
        started = time.monotonic()
        if self._barrier is not None:
            self._barrier.wait()
        time.sleep(self.latency)
        with self._lock:
            self.spans.append((started, time.monotonic()))
        index = int(Path(kwargs["watch_path"]).parent.name.split("-")[-1])
        Path(kwargs["watch_path"]).write_text(report("Body.", ONE_NIT if index == 2 else CLEAN), encoding="utf-8")
        return TurnResult(returncode=0)


def seams(turn_runner: ParallelFakeTurnRunner) -> dict[str, Any]:
    return {
        "template_text": TEMPLATE_TEXT,
        "turn_runner": turn_runner,
        "runner_factory": runner_factory,
        "budgets": Budgets(turn=TurnBudgets(turn_seconds=3600.0, stall_seconds=0.0)),
        "stage_timer": StageTimer("review", 3600.0),
    }


def test_all_reviewer_prompts_share_a_byte_for_byte_prefix(tmp_path: Path) -> None:
    request = make_request(tmp_path)
    rels = [reviewer_report_rel(1, index) for index in (1, 2, 3)]
    suffixes = [reviewer_prompt_suffix(rel) for rel in rels]
    prompts = [build_reviewer_prompt(TEMPLATE_TEXT, request, rel) for rel in rels]
    assert all(prompt.endswith(suffix) for prompt, suffix in zip(prompts, suffixes, strict=True))
    shared = [prompt[: len(prompt) - len(suffix)] for prompt, suffix in zip(prompts, suffixes, strict=True)]
    assert shared[0] == shared[1] == shared[2]
    assert len(shared[0]) > 0.9 * len(prompts[0])
    assert "REVIEWER TURN CONTRACT" in shared[0] and TRAILER_OPEN in shared[0]
    for rel in rels:
        assert rel not in shared[0]


def test_shared_prompt_prefix_folds_template_diff_and_contract(tmp_path: Path) -> None:
    request = make_request(tmp_path)
    prefix = shared_prompt_prefix("Review {target}.\n\n{change_diff}", request, "SHARED CONTRACT RULES")
    assert prefix.startswith("Review abc1234.")
    assert "print('hi')" in prefix
    assert prefix.endswith("SHARED CONTRACT RULES")


@pytest.mark.parametrize("value", [1, 2, 16])
def test_validate_reviewer_concurrency_accepts_positive_integers(value: int) -> None:
    assert validate_reviewer_concurrency(value) == value


@pytest.mark.parametrize("value", [0, -1, True, False, 1.5, "3", None])
def test_validate_reviewer_concurrency_rejects_other_values(value: Any) -> None:
    with pytest.raises(ValueError):
        validate_reviewer_concurrency(value)


def test_default_reviewer_concurrency_keeps_serial_mode() -> None:
    assert DEFAULT_REVIEWER_CONCURRENCY == 1


def _sleeping_review(index: int) -> tuple[int, float]:
    started = time.monotonic()
    time.sleep(LATENCY_SECONDS)
    return index, time.monotonic() - started


def test_concurrent_dispatch_reduces_wall_time_and_keeps_index_order() -> None:
    # why: the wall-clock ratio is load-sensitive, so overlap is proven by the barrier test below instead.
    assert [item[0] for item in dispatch_reviewers_concurrent([1, 2, 3], _sleeping_review, concurrency=1)] == [1, 2, 3]
    parallel = dispatch_reviewers_concurrent([3, 1, 2], _sleeping_review, concurrency=3)
    assert [item[0] for item in parallel] == [1, 2, 3]
    assert all(elapsed >= LATENCY_SECONDS for _, elapsed in parallel)


def test_concurrent_dispatch_reports_each_result_as_it_completes() -> None:
    saved: list[int] = []
    release = threading.Event()
    saved_before_last: list[bool] = []

    def on_result(index: int) -> None:
        saved.append(index)
        if sorted(saved) == [1, 2]:
            release.set()

    def runner(index: int) -> int:
        if index == 3:
            release.wait(timeout=10)
            saved_before_last.append(bool(saved))
        return index

    assert dispatch_reviewers_concurrent([1, 2, 3], runner, concurrency=3, on_result=on_result) == [1, 2, 3]
    assert saved_before_last == [True]
    assert sorted(saved) == [1, 2, 3]


class CountingTimer:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.credits: list[float] = []

    def credit(self, seconds: float) -> None:
        with self._lock:
            self.credits.append(seconds)


def test_concurrent_quota_waits_credit_the_stage_timer_once() -> None:
    slept: list[float] = []
    gate = QuotaGate(slept.append)
    timer = CountingTimer()
    barrier = threading.Barrier(2, timeout=10)

    def attempt() -> bool:
        barrier.wait()
        return gate.wait_for_reset(30.0, timer)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        outcomes = [future.result() for future in futures]

    assert sorted(outcomes) == [False, True]
    assert slept == [30.0]
    assert timer.credits == [30.0]


def test_concurrent_dispatch_only_overlaps_when_the_pool_runs_together() -> None:
    barrier = threading.Barrier(3, timeout=10)

    def rendezvous(index: int) -> int:
        barrier.wait()
        return index

    assert dispatch_reviewers_concurrent([2, 3, 1], rendezvous, concurrency=3) == [1, 2, 3]


def test_dispatch_with_empty_indices_returns_no_results() -> None:
    assert dispatch_reviewers_concurrent([], _sleeping_review, concurrency=3) == []


def test_run_ensemble_parallel_preserves_order_verdicts_and_consensus(tmp_path: Path) -> None:
    turn_runner = ParallelFakeTurnRunner(tmp_path, overlap=3)
    results = run_ensemble(
        make_request(tmp_path), agent="claude-agent", model="model-x", size=3, concurrency=3, **seams(turn_runner)
    )
    assert [result.index for result in results] == [1, 2, 3]
    assert [result.status for result in results] == [ReviewerStatus.COMPLETED] * 3
    assert results[0].verdict is ReviewerVerdict.APPROVED
    assert results[1].verdict is ReviewerVerdict.CHANGES_REQUESTED
    assert results[1].counts == ReviewCounts(nit=1)
    assert results[2].verdict is ReviewerVerdict.APPROVED
    assert all(result.elapsed_seconds is not None and result.elapsed_seconds >= LATENCY_SECONDS for result in results)
    starts = [span[0] for span in turn_runner.spans]
    ends = [span[1] for span in turn_runner.spans]
    assert max(starts) < min(ends)
    assert decide_consensus(results, 3, True, True) is ConsensusVerdict.CHANGES_REQUESTED
    assert not os.path.lexists(os.path.join(str(tmp_path), "tmp", "review", "iter-1"))


def test_run_ensemble_serial_concurrency_keeps_reviewers_isolated(tmp_path: Path) -> None:
    turn_runner = ParallelFakeTurnRunner(tmp_path)
    results = run_ensemble(
        make_request(tmp_path), agent="claude-agent", model="model-x", size=3, concurrency=1, **seams(turn_runner)
    )
    assert [result.index for result in results] == [1, 2, 3]
    ordered = sorted(turn_runner.spans)
    assert all(earlier[1] <= later[0] for earlier, later in itertools.pairwise(ordered))
    assert decide_consensus(results, 3, True, True) is ConsensusVerdict.CHANGES_REQUESTED


def test_cli_accepts_positive_reviewer_concurrency() -> None:
    args = build_parser().parse_args(["pr-1", "--reviewer-concurrency", "3"])
    assert args.reviewer_concurrency == 3


def test_cli_defaults_reviewer_concurrency_to_serial() -> None:
    args = build_parser().parse_args(["pr-1"])
    assert args.reviewer_concurrency == DEFAULT_REVIEWER_CONCURRENCY == 1


@pytest.mark.parametrize("value", ["0", "-2"])
def test_cli_rejects_non_positive_reviewer_concurrency(value: str) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["pr-1", f"--reviewer-concurrency={value}"])
