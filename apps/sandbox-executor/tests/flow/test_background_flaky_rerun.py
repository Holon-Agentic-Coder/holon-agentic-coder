from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.calibration_outcome import latest_summary_row
from sandbox_executor.entrypoint.test_failure_loop import MAX_FLAKY_RERUNS
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext, StageResult, StageStatus, run_review_stage
from sandbox_executor.flow.github import review_post
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review import loop as review_loop
from sandbox_executor.flow.review.background_measurement_record import (
    is_linked_flaky_row,
    is_passing_row,
    worktree_execution_rows,
)
from sandbox_executor.flow.review.background_rerun_checkout import _rerun_record_path
from sandbox_executor.flow.review.background_stage_lifetime import stage_measurement
from sandbox_executor.flow.review.background_suite_process import suite_record_path

from tests.flow.github.fake_github import FakeGitHub, checks_for, merge_view
from tests.flow.helpers import DEFERRED_EXECUTION_BRANCH as EXECUTION_BRANCH
from tests.flow.helpers import StubSuiteSpawns, _append_jsonl, _git, _verified_diff, deferred_review_context

GIT_OK = SimpleNamespace(returncode=0, stdout="", stderr="")
REAL_REVIEW_LOOP = review_loop.run_review_loop
FLAKY_ID = "tests/test_a.py::test_flaky"
FAILED_SUITE = TestMeasurement(0.9, 9, 1, 0, 1, None, f"FAILED {FLAKY_ID} - AssertionError", seconds=300.0)
UNPARSED_SUITE = TestMeasurement(0.9, 9, 1, 0, 1, None, "1 failed, 9 passed", seconds=300.0)
ID_RERUNS_OF_A_FLAKY_PASS = 1 + MAX_FLAKY_RERUNS


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", EXECUTION_BRANCH)
    return repo


@pytest.fixture
def no_foreground_suite(monkeypatch: pytest.MonkeyPatch, background_suite_spawns: StubSuiteSpawns) -> list[str]:
    calls: list[str] = []

    def refuse(_repo_dir: str, **_targeted: Any) -> TestMeasurement:
        calls.append("foreground")
        background_suite_spawns.events.append("foreground")
        return FAILED_SUITE

    monkeypatch.setattr(local_tests, "run_measurement", refuse)
    return calls


@pytest.fixture
def reports(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    texts: list[str] = []
    real_report = review_post.build_pr_review_consensus_report

    def kept_report(**kwargs: Any) -> str:
        texts.append(real_report(**kwargs))
        return texts[-1]

    monkeypatch.setattr(review_post, "build_pr_review_consensus_report", kept_report)
    return texts


def _ledger(repo: Path) -> Path:
    return repo / "holon-knowledge" / "ledger" / "executions.jsonl"


def _ledger_lines(repo: Path) -> list[str]:
    ledger_files = sorted((repo / "holon-knowledge" / "ledger").rglob("*.jsonl"))
    return [line for path in ledger_files for line in path.read_text(encoding="utf-8").splitlines()]


def _background_lines(repo: Path) -> list[str]:
    return [line for line in _ledger_lines(repo) if '"test_measurement": "background"' in line]


def _resumed(first: FlowContext) -> FlowContext:
    resumed = FlowContext.from_dict(first.to_dict())
    resumed.stage_results["execute"] = first.stage_results["execute"]
    return resumed


def _real_pass(context: FlowContext, github: FakeGitHub | None = None) -> dict[str, Any]:
    github = github or FakeGitHub(standing_view=merge_view())
    loop_result = REAL_REVIEW_LOOP(context, auto_pr=False, max_iterations=1, ci_registration_timeout=0, github=github)
    context.review_state["test_loop_result"] = loop_result
    return loop_result


def _green_ci_pass(context: FlowContext) -> dict[str, Any]:
    repo = Path(context.target_worktree)
    # why: committed ledger rows leave no pre-iteration commit, so the green CI run is of the reviewed head.
    _git(repo, "add", "holon-knowledge/ledger")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "ledger rows")
    checks = checks_for({"source": "github_cli", "all_passed": True})
    head = _git(repo, "rev-parse", "HEAD")
    github = FakeGitHub(standing_view=merge_view(), checks=checks, head_sha=head)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("shutil.which", lambda *_a, **_k: "/usr/bin/gh")
        mp.setattr(github, "pr_head_sha", lambda *_a, **_k: _git(repo, "rev-parse", "HEAD"))
        return _real_pass(context, github)


def _settled_unjudged_pass(context: FlowContext) -> dict[str, Any]:
    local_tests._ReviewTestGate(context, context.target_worktree)
    measurement = stage_measurement(context)
    assert measurement is not None
    # why: reading the result waits for the run, so close never races an unfinished suite thread.
    assert measurement.result_for(_git(Path(context.target_worktree), "rev-parse", "HEAD")) is not None
    return {"consensus": {"approved": False, "status": "failed"}, "mergeability": {"is_dirty": False}}


def _run_stage(context: FlowContext, passes: list[Callable[..., dict[str, Any]]]) -> StageResult:
    def review_pass(*, context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        context.review_iterations_done += 1
        return passes.pop(0)(context)

    with pytest.MonkeyPatch.context() as mp, _verified_diff():
        mp.setattr("shutil.which", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.stages.review.run_git", lambda *_a, **_k: GIT_OK)
        mp.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.stages.review._checkout_execution_branch", lambda *_a, **_k: None)
        mp.setattr("sandbox_executor.flow.review.loop.run_review_loop", review_pass)
        return run_review_stage(context)


def _background_rows(context: FlowContext) -> list[dict[str, Any]]:
    return [row for row in worktree_execution_rows(context) if row.get("test_measurement") == "background"]


def _failed_and_flaky_rows(context: FlowContext) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = _background_rows(context)
    failed_rows = [row for row in rows if "flaky_of" not in row and "failed_rerun_of" not in row]
    return failed_rows, [row for row in rows if "flaky_of" in row]


def _failed_rerun_rows(context: FlowContext) -> list[dict[str, Any]]:
    return [row for row in _background_rows(context) if "failed_rerun_of" in row]


def _assert_nothing_left(repo: Path, context: FlowContext, spawns: StubSuiteSpawns) -> None:
    assert stage_measurement(context) is None
    assert spawns.live() == []
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert all(not Path(checkout).parent.exists() for checkout in spawns.checkouts)
    assert not Path(suite_record_path(str(repo))).exists() and not Path(_rerun_record_path(str(repo))).exists()


def test_flaky_ids_that_pass_every_time_let_the_flow_go_on_with_one_full_suite(
    repo, background_suite_spawns, failing_id_reruns, no_foreground_suite, reports
):
    background_suite_spawns.outcome = FAILED_SUITE
    failing_id_reruns.passes = [True] * ID_RERUNS_OF_A_FLAKY_PASS
    context = deferred_review_context(repo)

    result = _run_stage(context, [_green_ci_pass])

    assert result.status == StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1 and no_foreground_suite == []
    assert failing_id_reruns.calls == [(FLAKY_ID,)] * ID_RERUNS_OF_A_FLAKY_PASS
    directories = failing_id_reruns.directories
    assert len(set(directories)) == ID_RERUNS_OF_A_FLAKY_PASS and str(repo) not in directories
    assert all(not Path(directory).parent.exists() for directory in directories)
    [failed], [flaky] = _failed_and_flaky_rows(context)
    assert (failed["test_exit_code"], failed["tests_failed"], failed["test_failing_ids"]) == (1, 1, [FLAKY_ID])
    assert flaky["flaky_of"] == failed["test_measurement_id"] and flaky["flaky_test_ids"] == [FLAKY_ID]
    assert (flaky["head_sha"], flaky["test_outcome"], flaky["test_pass_rate"]) == (
        failed["head_sha"],
        "passed_with_flaky",
        1.0,
    )
    assert latest_summary_row(worktree_execution_rows(context)) == flaky
    assert result.payload["flaky_test_ids"] == [FLAKY_ID]
    assert any(f"**Flaky tests:** `{FLAKY_ID}`" in text for text in reports)
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_the_failed_row_stays_byte_identical_after_the_flaky_row_is_written(
    repo, background_suite_spawns, failing_id_reruns, no_foreground_suite
):
    background_suite_spawns.outcome = FAILED_SUITE
    failing_id_reruns.passes = [True] * ID_RERUNS_OF_A_FLAKY_PASS
    context = deferred_review_context(repo)
    seen_lines: list[list[str]] = []

    def review_then_keep_ledger(ctx: FlowContext) -> dict[str, Any]:
        result = _real_pass(ctx)
        seen_lines.append(_ledger_lines(repo))
        return result

    _run_stage(context, [review_then_keep_ledger])

    failed_line = next(line for line in seen_lines[0] if '"test_measurement_id"' in line)
    assert failed_line in _ledger_lines(repo)
    assert len(background_suite_spawns.spawned()) == 1


def test_a_flaky_pass_still_waits_for_green_ci_of_the_head(
    repo, background_suite_spawns, failing_id_reruns, no_foreground_suite
):
    background_suite_spawns.outcome = FAILED_SUITE
    failing_id_reruns.passes = [True] * ID_RERUNS_OF_A_FLAKY_PASS
    context = deferred_review_context(repo)

    result = _run_stage(context, [_real_pass])

    assert result.status != StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1 and no_foreground_suite == []
    assert [len(rows) for rows in _failed_and_flaky_rows(context)] == [1, 1]
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_an_id_that_fails_again_blocks_and_reaches_the_resolver(
    repo, background_suite_spawns, failing_id_reruns, no_foreground_suite
):
    background_suite_spawns.outcome = FAILED_SUITE
    failing_id_reruns.passes = [True, False]
    context = deferred_review_context(repo)

    result = _run_stage(context, [_green_ci_pass])

    assert result.status != StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1 and no_foreground_suite == []
    assert failing_id_reruns.calls == [(FLAKY_ID,)] * 2
    evidence = context.review_state["test_loop_result"]["ci_checks"]["test_failure"]
    assert (evidence["status"], evidence["failing_ids"]) == ("blocked", [FLAKY_ID])
    [failed], flaky_rows = _failed_and_flaky_rows(context)
    [failed_rerun] = _failed_rerun_rows(context)
    assert flaky_rows == [] and "test_measurement_id" not in failed_rerun and "test_failing_ids" not in failed_rerun
    assert (failed_rerun["failed_rerun_of"], failed_rerun["failed_rerun_test_ids"], failed_rerun["test_outcome"]) == (
        failed["test_measurement_id"],
        [FLAKY_ID],
        "failed_rerun",
    )
    assert (failed_rerun["head_sha"], failed_rerun["test_exit_code"], failed_rerun["tests_failed"]) == (
        failed["head_sha"],
        1,
        1,
    )
    assert latest_summary_row(worktree_execution_rows(context)) == failed_rerun
    assert not is_passing_row(failed_rerun) and not is_linked_flaky_row(_background_rows(context), failed_rerun)
    assert any(f"failed again on the re-run of {FLAKY_ID}" in line for line in context.logs)
    _assert_nothing_left(repo, context, background_suite_spawns)


def _linked_flaky_row_of(failed: dict[str, Any]) -> dict[str, Any]:
    counts = {"test_pass_rate": 1.0, "tests_passed": 10, "tests_failed": 0, "tests_errored": 0, "test_exit_code": 0}
    kept = {key: value for key, value in failed.items() if key not in ("test_measurement_id", "test_failing_ids")}
    link = {
        "test_outcome": "passed_with_flaky",
        "flaky_test_ids": [FLAKY_ID],
        "flaky_of": failed["test_measurement_id"],
    }
    return {**kept, **counts, **link, "ledger_revision": failed["ledger_revision"] + 2}


@pytest.mark.parametrize("flaky_row_recorded_too", [False, True], ids=["failed-rerun-row", "and-a-linked-flaky-row"])
def test_a_resume_after_a_failed_rerun_stays_blocked_without_a_suite_or_a_rerun(
    repo, background_suite_spawns, failing_id_reruns, no_foreground_suite, flaky_row_recorded_too
):
    background_suite_spawns.outcome = FAILED_SUITE
    first = deferred_review_context(repo)
    _run_stage(first, [_settled_unjudged_pass])
    lines_of_the_failed_run = _background_lines(repo)
    failing_id_reruns.passes = [True, False]
    _run_stage(_resumed(first), [_real_pass])
    lines_of_the_failed_rerun = _background_lines(repo)
    [failed], _flaky_rows = _failed_and_flaky_rows(first)
    if flaky_row_recorded_too:
        _append_jsonl(_ledger(repo), _linked_flaky_row_of(failed))
    rows_before = _background_rows(first)

    failing_id_reruns.passes = [True] * ID_RERUNS_OF_A_FLAKY_PASS
    resumed = _resumed(first)
    result = _run_stage(resumed, [_green_ci_pass])

    assert result.status != StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1 and no_foreground_suite == []
    assert failing_id_reruns.calls == [(FLAKY_ID,)] * 2
    assert len(lines_of_the_failed_run) == 1 and lines_of_the_failed_rerun[:-1] == lines_of_the_failed_run
    assert '"failed_rerun_of"' in lines_of_the_failed_rerun[-1] and len(lines_of_the_failed_rerun) == 2
    assert _background_rows(resumed) == rows_before and len(_failed_rerun_rows(resumed)) == 1
    ci_checks = resumed.review_state["test_loop_result"]["ci_checks"]
    assert ci_checks["all_passed"] is False and FLAKY_ID in ci_checks["local_test_excerpt"]
    assert "flaky_test_ids" not in result.payload
    assert any("Reusing the recorded background test measurement" in line for line in resumed.logs)
    _assert_nothing_left(repo, resumed, background_suite_spawns)


def test_a_run_without_parsed_ids_blocks_without_any_id_rerun(
    repo, background_suite_spawns, failing_id_reruns, no_foreground_suite
):
    background_suite_spawns.outcome = UNPARSED_SUITE
    context = deferred_review_context(repo)

    result = _run_stage(context, [_green_ci_pass])

    assert result.status != StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1 and no_foreground_suite == []
    assert failing_id_reruns.calls == [] and failing_id_reruns.base_calls == []
    assert [len(rows) for rows in _failed_and_flaky_rows(context)] == [1, 0]
    _assert_nothing_left(repo, context, background_suite_spawns)


def test_a_resume_with_the_linked_row_reruns_nothing(
    repo, background_suite_spawns, failing_id_reruns, no_foreground_suite
):
    background_suite_spawns.outcome = FAILED_SUITE
    failing_id_reruns.passes = [True] * ID_RERUNS_OF_A_FLAKY_PASS
    first = deferred_review_context(repo)
    _run_stage(first, [_real_pass])
    rows_before = _background_rows(first)

    resumed = _resumed(first)
    result = _run_stage(resumed, [_green_ci_pass])

    assert result.status == StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1 and no_foreground_suite == []
    assert failing_id_reruns.calls == [(FLAKY_ID,)] * ID_RERUNS_OF_A_FLAKY_PASS
    assert _background_rows(resumed) == rows_before
    assert result.payload["flaky_test_ids"] == [FLAKY_ID]
    assert any("Reusing the recorded background test measurement" in line for line in resumed.logs)
    _assert_nothing_left(repo, resumed, background_suite_spawns)


def test_a_resume_without_the_linked_row_reruns_only_the_ids(
    repo, background_suite_spawns, failing_id_reruns, no_foreground_suite
):
    background_suite_spawns.outcome = FAILED_SUITE
    first = deferred_review_context(repo)
    _run_stage(first, [_settled_unjudged_pass])
    assert [len(rows) for rows in _failed_and_flaky_rows(first)] == [1, 0]
    assert failing_id_reruns.calls == []

    failing_id_reruns.passes = [True] * ID_RERUNS_OF_A_FLAKY_PASS
    resumed = _resumed(first)
    result = _run_stage(resumed, [_green_ci_pass])

    assert result.status == StageStatus.APPROVED
    assert len(background_suite_spawns.spawned()) == 1 and no_foreground_suite == []
    assert failing_id_reruns.calls == [(FLAKY_ID,)] * ID_RERUNS_OF_A_FLAKY_PASS
    [failed], [flaky] = _failed_and_flaky_rows(resumed)
    assert flaky["flaky_of"] == failed["test_measurement_id"]
    _assert_nothing_left(repo, resumed, background_suite_spawns)


def _failed_row(**fields: Any) -> dict[str, Any]:
    counts = {"test_pass_rate": 0.9, "tests_passed": 9, "tests_failed": 1, "tests_errored": 0, "test_exit_code": 1}
    row = {**counts, "head_sha": "a" * 40, "test_measurement_id": "m-1", "test_failing_ids": [FLAKY_ID]}
    return {**row, **fields}


def _flaky_row(**fields: Any) -> dict[str, Any]:
    counts = {"test_pass_rate": 1.0, "tests_passed": 10, "tests_failed": 0, "tests_errored": 0, "test_exit_code": 0}
    row = {**counts, "head_sha": "a" * 40, "test_outcome": "passed_with_flaky", "flaky_test_ids": [FLAKY_ID]}
    return {**row, "flaky_of": "m-1", **fields}


def _failed_rerun_row(**fields: Any) -> dict[str, Any]:
    counts = {"test_pass_rate": 0.9, "tests_passed": 9, "tests_failed": 1, "tests_errored": 0, "test_exit_code": 1}
    row = {**counts, "head_sha": "a" * 40, "test_outcome": "failed_rerun", "failed_rerun_test_ids": [FLAKY_ID]}
    return {**row, "failed_rerun_of": "m-1", **fields}


@pytest.mark.parametrize(
    ("rows", "linked"),
    [
        ([_failed_row(), _flaky_row()], True),
        ([_flaky_row()], False),
        ([_failed_row(head_sha="b" * 40), _flaky_row()], False),
        ([_failed_row(), _flaky_row(flaky_of="m-2")], False),
        ([_failed_row(), _flaky_row(flaky_test_ids=["tests/test_b.py::test_other"])], False),
        ([_failed_row(tests_failed=0), _flaky_row()], False),
        ([_failed_row(), _flaky_row(tests_failed=1)], False),
        ([_failed_row(test_exit_code=2), _flaky_row()], False),
        ([_failed_row(test_exit_code=124), _flaky_row()], False),
        ([_failed_row(tests_failed=2), _flaky_row()], False),
        ([_failed_row(tests_failed=True), _flaky_row()], False),
        ([_failed_row(tests_failed=0, tests_errored=1), _flaky_row()], True),
        ([_failed_row(), _failed_rerun_row(), _flaky_row()], False),
        ([_failed_row(), _failed_rerun_row(failed_rerun_test_ids=None), _flaky_row()], False),
        ([_failed_row(), _failed_rerun_row(failed_rerun_of="m-2"), _flaky_row()], True),
    ],
    ids=[
        "linked",
        "no-failed-row",
        "other-head",
        "other-measurement",
        "other-ids",
        "incoherent-failed",
        "failed-flaky",
        "usage-exit-code",
        "timeout-exit-code",
        "more-failures-than-ids",
        "boolean-count",
        "one-error-one-id",
        "failed-rerun-recorded",
        "failed-rerun-without-ids",
        "failed-rerun-of-another-measurement",
    ],
)
def test_a_flaky_row_passes_only_with_its_failed_row_of_the_same_head(rows, linked):
    assert is_linked_flaky_row(rows, rows[-1]) is linked
    assert is_passing_row(rows[-1]) is False
