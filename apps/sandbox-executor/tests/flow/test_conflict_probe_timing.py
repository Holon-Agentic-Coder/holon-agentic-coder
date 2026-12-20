from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sandbox_executor.flow.github.pr as pr_mod
import sandbox_executor.flow.stage_conflicts as conflicts_mod
from sandbox_executor.flow.github.pr import check_pr_mergeability
from sandbox_executor.flow.ledger_reconcile import ConflictResolutionError
from sandbox_executor.flow.stage_conflicts import check_and_resolve_stage_conflicts

from tests.flow.github.fake_github import FakeGitHub, merge_view


def _stub_monotonic(monkeypatch: pytest.MonkeyPatch, module: Any, *timestamps: float) -> None:
    ticks = iter(timestamps)
    monkeypatch.setattr(module.time, "monotonic", lambda: next(ticks))


def test_check_pr_mergeability_logs_start_and_end_with_elapsed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _stub_monotonic(monkeypatch, pr_mod, 100.0, 101.25)
    logged: list[str] = []
    fake_gh = FakeGitHub(standing_view=merge_view("MERGEABLE", "CLEAN"))

    with caplog.at_level(logging.INFO, logger=pr_mod.logger.name):
        result = check_pr_mergeability(
            str(tmp_path),
            "feature-1",
            target_branch="main",
            github=fake_gh,
            log=logged.append,
        )

    expected = [
        "conflict probe start: branch=feature-1 target=main",
        "conflict probe end: branch=feature-1 target=main outcome=MERGEABLE elapsed=1.25s",
    ]
    assert result["mergeable"] == "MERGEABLE"
    assert result["is_dirty"] is False
    assert logged == expected
    assert caplog.messages == expected


def test_check_pr_mergeability_logs_end_on_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _stub_monotonic(monkeypatch, pr_mod, 200.0, 200.5)
    logged: list[str] = []

    def fail_local(_repo_dir: str, _branch: str, _target: str) -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(pr_mod, "_local_mergeability", fail_local)

    with caplog.at_level(logging.INFO, logger=pr_mod.logger.name), pytest.raises(RuntimeError, match="boom"):
        check_pr_mergeability(
            str(tmp_path),
            "feature-err",
            target_branch="main",
            github=FakeGitHub(available=False),
            log=logged.append,
        )

    expected = [
        "conflict probe start: branch=feature-err target=main",
        "conflict probe end: branch=feature-err target=main outcome=error elapsed=0.50s",
    ]
    assert logged == expected
    assert caplog.messages == expected


def test_check_pr_mergeability_logs_to_logger_when_log_is_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _stub_monotonic(monkeypatch, pr_mod, 50.0, 50.1)
    fake_gh = FakeGitHub(standing_view=merge_view("CONFLICTING", "DIRTY"))

    with caplog.at_level(logging.INFO, logger=pr_mod.logger.name):
        result = check_pr_mergeability(
            str(tmp_path),
            "feature-default",
            target_branch="main",
            github=fake_gh,
        )

    expected = [
        "conflict probe start: branch=feature-default target=main",
        "conflict probe end: branch=feature-default target=main outcome=CONFLICTING elapsed=0.10s",
    ]
    assert result["mergeable"] == "CONFLICTING"
    assert caplog.messages == expected


def test_check_and_resolve_stage_conflicts_logs_timing_and_forwards_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _stub_monotonic(monkeypatch, conflicts_mod, 300.0, 302.75)
    logged: list[str] = []
    forwarded_kwargs: dict[str, Any] = {}

    def fake_mergeability(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        forwarded_kwargs.update(kwargs)
        return {"mergeable": "MERGEABLE", "is_dirty": False}

    monkeypatch.setattr(conflicts_mod, "run_git", lambda *_a, **_k: SimpleNamespace(stdout="", returncode=0))
    monkeypatch.setattr(conflicts_mod, "check_pr_mergeability", fake_mergeability)

    with caplog.at_level(logging.INFO, logger=conflicts_mod.logger.name):
        result = check_and_resolve_stage_conflicts(
            str(tmp_path),
            target_branch="main",
            stage_name="stage3",
            branch="feature-clean",
            log=logged.append,
        )

    expected = [
        "conflict probe start: stage=stage3 branch=feature-clean target=main",
        "conflict probe end: stage=stage3 branch=feature-clean status=clean elapsed=2.75s",
    ]
    assert result["status"] == "clean"
    assert result["conflicts_detected"] is False
    assert forwarded_kwargs["log"] == logged.append
    assert logged == expected
    assert caplog.messages == expected


def test_check_and_resolve_stage_conflicts_logs_end_on_unresolved_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _stub_monotonic(monkeypatch, conflicts_mod, 400.0, 401.5)
    logged: list[str] = []
    monkeypatch.setattr(
        conflicts_mod,
        "run_git",
        lambda *_a, **_k: SimpleNamespace(stdout="UU src/main.py\n", returncode=0),
    )

    with (
        caplog.at_level(logging.INFO, logger=conflicts_mod.logger.name),
        pytest.raises(ConflictResolutionError, match="Unresolvable code conflicts"),
    ):
        check_and_resolve_stage_conflicts(
            str(tmp_path),
            target_branch="main",
            stage_name="stage4",
            branch="feature-conflict",
            log=logged.append,
        )

    expected = [
        "conflict probe start: stage=stage4 branch=feature-conflict target=main",
        "conflict probe end: stage=stage4 branch=feature-conflict status=unresolved elapsed=1.50s",
    ]
    assert logged == expected
    assert caplog.messages == expected


def test_check_and_resolve_stage_conflicts_logs_end_on_unexpected_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _stub_monotonic(monkeypatch, conflicts_mod, 500.0, 500.25)
    logged: list[str] = []

    def fail_detect(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("probe crash")

    monkeypatch.setattr(conflicts_mod, "detect_stage_conflicts", fail_detect)

    with (
        caplog.at_level(logging.INFO, logger=conflicts_mod.logger.name),
        pytest.raises(RuntimeError, match="probe crash"),
    ):
        check_and_resolve_stage_conflicts(
            str(tmp_path),
            target_branch="main",
            stage_name="stage3",
            branch="feature-boom",
            log=logged.append,
        )

    expected = [
        "conflict probe start: stage=stage3 branch=feature-boom target=main",
        "conflict probe end: stage=stage3 branch=feature-boom status=error elapsed=0.25s",
    ]
    assert logged == expected
    assert caplog.messages == expected
