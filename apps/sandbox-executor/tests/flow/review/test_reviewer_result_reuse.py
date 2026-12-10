from __future__ import annotations

import json
import logging
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.review_ensemble import ReviewerResult, ReviewerStatus, ReviewerVerdict, run_ensemble
from sandbox_executor.reviewer_result_store import REVIEWER_RESULTS_DIR, PassKey, saved_pass

from tests.test_review_ensemble import ONE_NIT, FakeTurnRunner, make_request, report, seams

HEAD = "abc1234"
OTHER_HEAD = "def5678"
DETAIL = "### Finding detail\n\nRole: maintainability. Recommendation: rename `helper` to `greet`."


class ContainerDied(BaseException):
    pass


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def clean(index: int) -> tuple[Any, ...]:
    return ("write", report(f"Clean {index}."))


def crashed() -> tuple[Any, ...]:
    return ("exit", 1, "agent crashed")


def ensemble(
    repo_dir: Path,
    actions: list[tuple[Any, ...]],
    *,
    iteration: int = 1,
    head_sha: str = HEAD,
    **request_fields: Any,
) -> tuple[list[ReviewerResult], FakeTurnRunner]:
    turn_runner = FakeTurnRunner(repo_dir, actions)
    request = replace(make_request(repo_dir), iteration=iteration, head_sha=head_sha, **request_fields)
    results = run_ensemble(request, agent="claude-agent", model="model-x", size=3, **seams(turn_runner))
    return results, turn_runner


def dispatched(turn_runner: FakeTurnRunner) -> list[str]:
    return [Path(call.watch_path).parent.name for call in turn_runner.calls]


def pass_dir(repo_dir: Path, iteration: int) -> Path:
    return repo_dir / ".git" / REVIEWER_RESULTS_DIR / f"iter-{iteration}"


def test_resume_on_the_same_head_dispatches_only_the_failed_slots(repo: Path, caplog: pytest.LogCaptureFixture) -> None:
    first, _ = ensemble(repo, [clean(1), crashed(), crashed()])
    caplog.set_level(logging.INFO, logger="sandbox_executor.review_ensemble")
    results, turn_runner = ensemble(repo, [clean(2), clean(3)], iteration=2)
    assert dispatched(turn_runner) == ["reviewer-2", "reviewer-3"]
    assert [result.index for result in results] == [1, 2, 3]
    kept = results[0]
    assert kept.status is ReviewerStatus.COMPLETED
    assert (kept.verdict, kept.counts, kept.findings) == (first[0].verdict, first[0].counts, first[0].findings)
    assert kept.report_text == first[0].report_text
    assert kept.report_path == "tmp/review/iter-2/reviewer-1/report.md"
    assert kept.elapsed_seconds is None
    assert (
        f"Reviewer 1 (claude-agent) APPROVED kept from iteration 1 on unchanged head {HEAD}; not dispatched again."
        in caplog.messages
    )
    assert sorted(path.name for path in pass_dir(repo, 2).iterdir()) == [
        "reviewer-1.json",
        "reviewer-2.json",
        "reviewer-3.json",
    ]


def test_kept_changes_requested_reviewer_keeps_its_findings_and_report_detail(repo: Path) -> None:
    ensemble(repo, [("write", report(DETAIL, ONE_NIT)), crashed(), crashed()])
    results, turn_runner = ensemble(repo, [clean(2), clean(3)], iteration=2)
    assert dispatched(turn_runner) == ["reviewer-2", "reviewer-3"]
    kept = results[0]
    assert kept.verdict is ReviewerVerdict.CHANGES_REQUESTED
    assert kept.counts == ONE_NIT.counts
    assert kept.findings == ONE_NIT.findings
    assert DETAIL in (kept.report_text or "")


def test_in_place_rerun_after_the_ensemble_died_dispatches_only_the_unfinished_reviewers(repo: Path) -> None:
    with pytest.raises(ContainerDied):
        ensemble(repo, [clean(1), ("raise", ContainerDied())])
    results, turn_runner = ensemble(repo, [clean(2), clean(3)])
    assert dispatched(turn_runner) == ["reviewer-2", "reviewer-3"]
    assert [result.status for result in results] == [ReviewerStatus.COMPLETED] * 3


def test_changed_head_dispatches_every_reviewer(repo: Path) -> None:
    ensemble(repo, [clean(1), crashed(), crashed()])
    _, turn_runner = ensemble(repo, [clean(1), clean(2), clean(3)], iteration=2, head_sha=OTHER_HEAD)
    assert len(turn_runner.calls) == 3


@pytest.mark.parametrize(
    "scope_change",
    [
        {"diff_text": "diff --git a/other.py b/other.py\n"},
        {"base_ref": "origin/release"},
        {"pr_body": "Another description."},
    ],
    ids=["diff", "base", "body"],
)
def test_same_head_with_another_review_scope_dispatches_every_reviewer(
    repo: Path, scope_change: dict[str, str]
) -> None:
    ensemble(repo, [clean(1), crashed(), crashed()])
    _, turn_runner = ensemble(repo, [clean(1), clean(2), clean(3)], iteration=2, **scope_change)
    assert len(turn_runner.calls) == 3


def test_full_earlier_pass_on_the_same_head_dispatches_every_reviewer(repo: Path) -> None:
    ensemble(repo, [clean(1), clean(2), clean(3)])
    _, turn_runner = ensemble(repo, [clean(1), clean(2), clean(3)], iteration=2)
    assert len(turn_runner.calls) == 3


def test_later_pass_on_another_head_after_the_partial_pass_dispatches_every_reviewer(repo: Path) -> None:
    ensemble(repo, [clean(1), crashed(), crashed()])
    ensemble(repo, [clean(1), crashed(), crashed()], iteration=2, head_sha=OTHER_HEAD)
    _, turn_runner = ensemble(repo, [clean(1), clean(2), clean(3)], iteration=3)
    assert len(turn_runner.calls) == 3


def test_saved_pass_newer_than_the_requested_iteration_dispatches_every_reviewer(repo: Path) -> None:
    ensemble(repo, [clean(1), crashed(), crashed()], iteration=3)
    _, turn_runner = ensemble(repo, [clean(1), clean(2), clean(3)], iteration=2)
    assert len(turn_runner.calls) == 3


def rewrite_reviewer(path: Path, reviewer: dict[str, Any]) -> None:
    saved = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**saved, "reviewer": reviewer}), encoding="utf-8")


@pytest.mark.parametrize(
    "damage",
    [
        lambda path: path.write_text("{not json", encoding="utf-8"),
        lambda path: rewrite_reviewer(path, {"index": 1, "status": "COMPLETED"}),
        lambda path: rewrite_reviewer(
            path, {**json.loads(path.read_text(encoding="utf-8"))["reviewer"], "findings": ["not an object"]}
        ),
    ],
    ids=["unreadable", "verdict-less", "finding-not-an-object"],
)
def test_damaged_saved_file_is_dispatched_again(repo: Path, damage: Any) -> None:
    ensemble(repo, [clean(1), clean(2), crashed()])
    damage(pass_dir(repo, 1) / "reviewer-1.json")
    results, turn_runner = ensemble(repo, [clean(1), clean(3)], iteration=2)
    assert dispatched(turn_runner) == ["reviewer-1", "reviewer-3"]
    assert [result.status for result in results] == [ReviewerStatus.COMPLETED] * 3


def write_saved(repo_dir: Path, iteration: int, name: str, head_sha: str = HEAD) -> None:
    directory = pass_dir(repo_dir, iteration)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"head_sha": head_sha, "iteration": iteration, "reviewer": {"index": iteration}}
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")


def test_saved_pass_reads_the_latest_pass_up_to_the_iteration_and_ignores_other_names(repo: Path) -> None:
    write_saved(repo, 1, "reviewer-1.json")
    write_saved(repo, 2, "reviewer-2.json")
    write_saved(repo, 2, "notes.txt")
    write_saved(repo, 2, "reviewer-x.json")
    write_saved(repo, 5, "reviewer-1.json")
    (pass_dir(repo, 2) / "reviewer-3").mkdir()
    (repo / ".git" / REVIEWER_RESULTS_DIR / "stray").mkdir()
    assert saved_pass(str(repo), 4, PassKey(HEAD)) == (2, {2: {"index": 2}})
    assert saved_pass(str(repo), 1, PassKey(HEAD)) == (1, {1: {"index": 1}})


def test_saved_pass_returns_none_for_another_head_or_no_earlier_pass(repo: Path) -> None:
    assert saved_pass(str(repo), 3, PassKey(HEAD)) is None
    write_saved(repo, 2, "reviewer-1.json", head_sha=OTHER_HEAD)
    assert saved_pass(str(repo), 3, PassKey(HEAD)) is None
    assert saved_pass(str(repo), 1, PassKey(HEAD)) is None


def test_without_a_git_directory_nothing_is_saved_or_reused(tmp_path: Path) -> None:
    ensemble(tmp_path, [clean(1), crashed(), crashed()])
    _, turn_runner = ensemble(tmp_path, [clean(1), clean(2), clean(3)], iteration=2)
    assert len(turn_runner.calls) == 3
    assert not list(tmp_path.rglob(f"*{REVIEWER_RESULTS_DIR}*"))


def test_saved_pass_returns_none_when_the_pass_directory_cannot_be_listed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_saved(repo, 1, "reviewer-1.json")
    unlistable = str(pass_dir(repo, 1))
    real_listdir = os.listdir

    def listdir(path: Any) -> list[str]:
        if str(path) == unlistable:
            raise PermissionError(path)
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", listdir)
    assert saved_pass(str(repo), 1, PassKey(HEAD)) is None
