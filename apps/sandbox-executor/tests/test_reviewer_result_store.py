from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.review_ensemble import (
    ReviewerResult,
    ReviewerStatus,
    deserialize_reviewer_result,
    run_ensemble,
)
from sandbox_executor.reviewer_result_store import REVIEWER_RESULTS_DIR, PassKey, persist_reviewer_result
from sandbox_executor.turns import TurnResult

from tests.test_review_ensemble import ONE_NIT, FakeTurnRunner, make_request, report, seams


class ContainerDied(BaseException):
    pass


class SavedFilesRecordingTurnRunner(FakeTurnRunner):
    def __init__(self, repo_dir: Path, actions: list[tuple[Any, ...]], results_dir: Path) -> None:
        super().__init__(repo_dir, actions)
        self.results_dir = results_dir
        self.saved_before_turn: list[list[str]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> TurnResult:
        self.saved_before_turn.append(sorted(path.name for path in self.results_dir.glob("reviewer-*.json")))
        return super().__call__(cmd, **kwargs)


def ensemble(repo_dir: Path, actions: list[tuple[Any, ...]], size: int = 3) -> list[ReviewerResult]:
    turn_runner = FakeTurnRunner(repo_dir, actions)
    return run_ensemble(make_request(repo_dir), agent="claude-agent", model="model-x", size=size, **seams(turn_runner))


def saved_files(git_dir: Path, iteration: int = 1) -> list[str]:
    return sorted(path.name for path in (git_dir / REVIEWER_RESULTS_DIR / f"iter-{iteration}").glob("*"))


def load_saved(git_dir: Path, index: int, iteration: int = 1) -> dict[str, Any]:
    path = git_dir / REVIEWER_RESULTS_DIR / f"iter-{iteration}" / f"reviewer-{index}.json"
    return json.loads(path.read_text(encoding="utf-8"))


MIXED_ACTIONS: list[tuple[Any, ...]] = [
    ("write", report("Clean.")),
    ("write", report("One nit.", ONE_NIT)),
    ("exit", 1, "agent crashed"),
]


def test_each_result_is_saved_before_the_next_reviewer_starts(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    turn_runner = SavedFilesRecordingTurnRunner(
        tmp_path, list(MIXED_ACTIONS), git_dir / REVIEWER_RESULTS_DIR / "iter-1"
    )
    run_ensemble(make_request(tmp_path), agent="claude-agent", model="model-x", size=3, **seams(turn_runner))
    assert turn_runner.saved_before_turn == [[], ["reviewer-1.json"], ["reviewer-1.json", "reviewer-2.json"]]
    assert saved_files(git_dir) == ["reviewer-1.json", "reviewer-2.json", "reviewer-3.json"]


def test_saved_files_round_trip_to_the_returned_results(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    results = ensemble(tmp_path, list(MIXED_ACTIONS))
    assert [result.status for result in results] == [
        ReviewerStatus.COMPLETED,
        ReviewerStatus.COMPLETED,
        ReviewerStatus.FAILED,
    ]
    for result in results:
        saved = load_saved(git_dir, result.index)
        assert saved["head_sha"] == "abc1234"
        assert saved["iteration"] == 1
        assert saved["reviewer"]["report_text"] == result.report_text
        restored = deserialize_reviewer_result(saved["reviewer"])
        assert restored.index == result.index
        assert restored.status == result.status
        assert restored.verdict == result.verdict
        assert restored.counts == result.counts
        assert restored.findings == result.findings
        assert restored.failure_reason == result.failure_reason


def test_container_death_leaves_the_finished_reviewers_files(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    with pytest.raises(ContainerDied):
        ensemble(tmp_path, [("write", report("Clean.")), ("raise", ContainerDied())])
    assert saved_files(git_dir) == ["reviewer-1.json"]


@pytest.mark.parametrize("absolute", [True, False], ids=["absolute", "relative"])
def test_linked_worktree_saves_in_the_git_directory_it_points_to(tmp_path: Path, absolute: bool) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    git_dir = tmp_path / "common" / "worktrees" / "wt"
    git_dir.mkdir(parents=True)
    pointer = str(git_dir) if absolute else "../common/worktrees/wt"
    (worktree / ".git").write_text(f"gitdir: {pointer}\n", encoding="utf-8")
    ensemble(worktree, [("write", report(f"Clean {index}.")) for index in (1, 2, 3)])
    assert saved_files(git_dir) == ["reviewer-1.json", "reviewer-2.json", "reviewer-3.json"]
    assert sorted(path.name for path in worktree.rglob("*") if path.is_file()) == [".git"]


def test_rerun_of_a_full_pass_replaces_the_saved_file(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    ensemble(tmp_path, [("write", report("Clean."))], size=1)
    assert load_saved(git_dir, 1)["reviewer"]["verdict"] == "APPROVED"
    ensemble(tmp_path, [("write", report("One nit.", ONE_NIT))], size=1)
    assert load_saved(git_dir, 1)["reviewer"]["verdict"] == "CHANGES_REQUESTED"
    assert saved_files(git_dir) == ["reviewer-1.json"]


@pytest.mark.parametrize("dot_git", [None, "gitdir: missing-dir\n", "not a pointer\n"])
def test_without_a_usable_git_directory_nothing_is_saved(tmp_path: Path, dot_git: str | None) -> None:
    if dot_git is not None:
        (tmp_path / ".git").write_text(dot_git, encoding="utf-8")
    results = ensemble(tmp_path, [("write", report(f"Clean {index}.")) for index in (1, 2, 3)])
    assert [result.status for result in results] == [ReviewerStatus.COMPLETED] * 3
    assert not list(tmp_path.rglob(f"*{REVIEWER_RESULTS_DIR}*"))


def test_unwritable_results_directory_warns_per_reviewer_and_the_ensemble_goes_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / REVIEWER_RESULTS_DIR).write_text("in the way", encoding="utf-8")
    caplog.set_level(logging.WARNING, logger="sandbox_executor.reviewer_result_store")
    results = ensemble(tmp_path, [("write", report(f"Clean {index}.")) for index in (1, 2, 3)])
    assert [result.status for result in results] == [ReviewerStatus.COMPLETED] * 3
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings == [
        f"Could not save reviewer {index}'s result (NotADirectoryError); the ensemble goes on." for index in (1, 2, 3)
    ]


def test_unserialisable_payload_leaves_no_file(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    assert persist_reviewer_result(str(tmp_path), 1, 1, PassKey("abc1234"), {"value": object()}) is None
    assert saved_files(git_dir) == []
