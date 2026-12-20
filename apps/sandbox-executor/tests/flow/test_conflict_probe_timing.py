from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sandbox_executor.flow.github.pr as pr_mod
import sandbox_executor.flow.stage_conflicts as conflicts_mod
from sandbox_executor.flow import ConflictResolutionError, check_and_resolve_stage_conflicts
from sandbox_executor.flow.github.pr import check_pr_mergeability

from tests.flow.github.fake_github import FakeGitHub, merge_view


def _git_proc(stdout: str = "", returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(stdout=stdout, returncode=returncode)


def test_check_pr_mergeability_logs_start_and_end_with_elapsed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ticks = iter([100.0, 101.25])
    monkeypatch.setattr(pr_mod.time, "monotonic", lambda: next(ticks))
    fake_github = FakeGitHub(views=[merge_view(mergeable="MERGEABLE", state="CLEAN", number=42)])
    recorded: list[str] = []

    with caplog.at_level(logging.INFO, logger=pr_mod.__name__):
        result = check_pr_mergeability(
            str(tmp_path),
            "feat/timing",
            target_branch="main",
            github=fake_github,
            log=recorded.append,
        )

    expected = [
        "conflict probe start: branch=feat/timing target=main",
        "conflict probe end: branch=feat/timing target=main outcome=MERGEABLE elapsed=1.25s",
    ]
    assert result["mergeable"] == "MERGEABLE"
    assert result["is_dirty"] is False
    assert result["pr_number"] == 42
    assert recorded == expected
    assert caplog.messages == expected


def test_check_pr_mergeability_logs_end_on_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ticks = iter([50.0, 52.5])
    monkeypatch.setattr(pr_mod.time, "monotonic", lambda: next(ticks))

    def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("local probe failed")

    monkeypatch.setattr(pr_mod, "_local_mergeability", _boom)
    fake_github = FakeGitHub(available=False)
    recorded: list[str] = []

    with (
        caplog.at_level(logging.INFO, logger=pr_mod.__name__),
        pytest.raises(RuntimeError, match="local probe failed"),
    ):
        check_pr_mergeability(
            str(tmp_path),
            "feat/err",
            target_branch="main",
            github=fake_github,
            log=recorded.append,
        )

    expected = [
        "conflict probe start: branch=feat/err target=main",
        "conflict probe end: branch=feat/err target=main outcome=error elapsed=2.50s",
    ]
    assert recorded == expected
    assert caplog.messages == expected


def test_check_pr_mergeability_default_log_none_emits_to_logger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ticks = iter([10.0, 10.75])
    monkeypatch.setattr(pr_mod.time, "monotonic", lambda: next(ticks))
    fake_github = FakeGitHub(views=[merge_view(mergeable="CONFLICTING", state="DIRTY", number=7)])

    with caplog.at_level(logging.INFO, logger=pr_mod.__name__):
        result = check_pr_mergeability(str(tmp_path), "feat/default", target_branch="main", github=fake_github)

    assert result["mergeable"] == "CONFLICTING"
    assert caplog.messages == [
        "conflict probe start: branch=feat/default target=main",
        "conflict probe end: branch=feat/default target=main outcome=CONFLICTING elapsed=0.75s",
    ]


def test_check_and_resolve_stage_conflicts_logs_timing_and_forwards_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ticks = iter([200.0, 203.4])
    monkeypatch.setattr(conflicts_mod.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(conflicts_mod, "run_git", lambda *_args, **_kwargs: _git_proc(""))
    captured_kwargs: dict[str, Any] = {}

    def _fake_probe(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        captured_kwargs.update(kwargs)
        return {"mergeable": "MERGEABLE", "is_dirty": False}

    monkeypatch.setattr(conflicts_mod, "check_pr_mergeability", _fake_probe)
    recorded: list[str] = []

    def _record(message: str) -> None:
        recorded.append(message)

    with caplog.at_level(logging.INFO, logger=conflicts_mod.__name__):
        result = check_and_resolve_stage_conflicts(
            str(tmp_path),
            target_branch="main",
            stage_name="execute",
            branch="feat/stage",
            log=_record,
        )

    expected = [
        "conflict probe start: stage=execute branch=feat/stage target=main",
        "conflict probe end: stage=execute branch=feat/stage status=clean elapsed=3.40s",
    ]
    assert result["status"] == "clean"
    assert result["conflicts_detected"] is False
    assert result["resolved"] is True
    assert captured_kwargs.get("log") is _record
    assert recorded == expected
    assert caplog.messages == expected


def test_check_and_resolve_stage_conflicts_logs_end_on_unresolved_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ticks = iter([300.0, 301.25])
    monkeypatch.setattr(conflicts_mod.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(conflicts_mod, "run_git", lambda *_args, **_kwargs: _git_proc("UU src/main.py\n"))
    recorded: list[str] = []

    with (
        caplog.at_level(logging.INFO, logger=conflicts_mod.__name__),
        pytest.raises(ConflictResolutionError, match="Unresolvable code conflicts"),
    ):
        check_and_resolve_stage_conflicts(
            str(tmp_path),
            target_branch="main",
            stage_name="review",
            branch="feat/conflict",
            log=recorded.append,
        )

    expected = [
        "conflict probe start: stage=review branch=feat/conflict target=main",
        "conflict probe end: stage=review branch=feat/conflict status=unresolved elapsed=1.25s",
    ]
    assert recorded == expected
    assert caplog.messages == expected


def test_check_and_resolve_stage_conflicts_omits_log_kwarg_when_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ticks = iter([400.0, 400.5])
    monkeypatch.setattr(conflicts_mod.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(conflicts_mod, "run_git", lambda *_args, **_kwargs: _git_proc(""))
    captured_kwargs: dict[str, Any] = {}

    def _fake_probe(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        captured_kwargs.update(kwargs)
        return {"mergeable": "MERGEABLE", "is_dirty": False}

    monkeypatch.setattr(conflicts_mod, "check_pr_mergeability", _fake_probe)

    with caplog.at_level(logging.INFO, logger=conflicts_mod.__name__):
        result = check_and_resolve_stage_conflicts(
            str(tmp_path),
            target_branch="main",
            stage_name="review",
            branch="feat/nolog",
        )

    assert result["status"] == "clean"
    assert "log" not in captured_kwargs
    assert caplog.messages == [
        "conflict probe start: stage=review branch=feat/nolog target=main",
        "conflict probe end: stage=review branch=feat/nolog status=clean elapsed=0.50s",
    ]
