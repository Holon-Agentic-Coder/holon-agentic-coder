from __future__ import annotations

import functools
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import watch_slots
from sandbox_executor.cli.commands.watch_slots_card_mover import GhProjectCardMover
from sandbox_executor.orchestration.card_moves import CardMoveError
from tests.orchestration.test_watch_slots_table_mode import HubAbsentListener, _run_cli, _write_table


class StopWatching(Exception):
    pass


class Recorder:
    def __init__(self, stop_after_sleeps: int | None = None) -> None:
        self.events: list[str] = []
        self.worktrees: list[Path] = []
        self.orchestrator_kwargs: list[dict[str, object]] = []
        self.sleeps = 0
        self.stop_after_sleeps = stop_after_sleeps

    def build_orchestrator(self, **kwargs: object) -> Recorder:
        self.orchestrator_kwargs.append(kwargs)
        return self

    def run_pass(self) -> dict[str, object]:
        self.events.append("pass")
        return {"slots": [], "queue": []}

    def gh(self, args: Sequence[str], worktree: Path) -> subprocess.CompletedProcess[str]:
        self.worktrees.append(worktree)
        if list(args[:2]) == ["pr", "list"]:
            self.events.append("settle")
        return subprocess.CompletedProcess(list(args), 0, json.dumps([]), "")

    def git(self, args: Sequence[str], worktree: Path) -> subprocess.CompletedProcess[str]:
        self.worktrees.append(worktree)
        return subprocess.CompletedProcess(list(args), 0, "", "")

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        if self.stop_after_sleeps is not None and self.sleeps >= self.stop_after_sleeps:
            raise StopWatching

    def time(self) -> float:
        return 1_000.0


def install(monkeypatch: pytest.MonkeyPatch, recorder: Recorder) -> None:
    monkeypatch.setattr(watch_slots, "SlotOrchestrator", recorder.build_orchestrator)
    runners = {"gh": recorder.gh, "git": recorder.git}
    monkeypatch.setattr(
        watch_slots, "worktree_runner", lambda tool, worktree: functools.partial(runners[tool], worktree=worktree)
    )
    monkeypatch.setattr(watch_slots, "time", recorder)
    monkeypatch.setattr(watch_slots, "PushWakeListener", HubAbsentListener)


def test_the_parser_accepts_the_settlement_options() -> None:
    defaults = build_parser().parse_args(["watch-slots", "--slot-table", "slots.json"])
    assert defaults.settle_superseded is False
    assert defaults.target_worktree == "."
    args = build_parser().parse_args(
        ["watch-slots", "--slot-table", "slots.json", "--settle-superseded", "--target-worktree", "repo"]
    )
    assert args.settle_superseded is True
    assert args.target_worktree == "repo"


def test_without_the_flag_the_orchestrator_is_built_as_before_and_gh_never_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = Recorder()
    install(monkeypatch, recorder)
    table = _write_table(tmp_path)
    assert _run_cli(["watch-slots", "--slot-table", str(table), "--once"]) == 0
    assert [
        {key: value for key, value in kwargs.items() if key != "seams"} for kwargs in recorder.orchestrator_kwargs
    ] == [
        {
            "slot_table_path": table,
            "state_dir": tmp_path / "slot-state",
            "lease_dir": tmp_path / "slot-leases",
            "grace_seconds": 30.0,
        }
    ]
    assert recorder.events == ["pass"]
    assert recorder.worktrees == []


def test_once_with_the_flag_settles_once_before_the_single_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = Recorder()
    install(monkeypatch, recorder)
    table = _write_table(tmp_path)
    worktree = tmp_path / "repo"
    argv = [
        "watch-slots",
        "--slot-table",
        str(table),
        "--once",
        "--settle-superseded",
        "--target-worktree",
        str(worktree),
    ]
    assert _run_cli(argv) == 0
    assert recorder.events == ["settle", "pass"]
    assert recorder.worktrees == [worktree]
    assert recorder.orchestrator_kwargs[0].keys() == {
        "slot_table_path",
        "state_dir",
        "lease_dir",
        "grace_seconds",
        "seams",
    }


def test_watching_with_the_flag_settles_before_every_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder(stop_after_sleeps=2)
    install(monkeypatch, recorder)
    table = _write_table(tmp_path)
    with pytest.raises(StopWatching):
        _run_cli(["watch-slots", "--slot-table", str(table), "--settle-superseded", "--target-worktree", "repo"])
    assert recorder.events == ["settle", "pass", "settle", "pass"]
    assert set(recorder.worktrees) == {Path("repo")}


def test_the_settlement_built_for_the_flag_moves_cards_through_the_worktree_gh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = Recorder()
    install(monkeypatch, recorder)
    args = build_parser().parse_args(
        ["watch-slots", "--slot-table", "slots.json", "--settle-superseded", "--target-worktree", str(tmp_path)]
    )
    settlement = watch_slots._superseded_settlement(args, tmp_path)
    assert settlement is not None
    _sources, _ledger, card_moves = settlement.args
    mover = card_moves.mover
    assert isinstance(mover, GhProjectCardMover)
    with pytest.raises(CardMoveError):
        mover.move("17", "Ready")
    assert recorder.worktrees == [tmp_path]


def test_without_the_flag_no_settlement_or_mover_is_built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder()
    install(monkeypatch, recorder)
    args = build_parser().parse_args(["watch-slots", "--slot-table", "slots.json"])
    assert watch_slots._superseded_settlement(args, tmp_path) is None
    assert recorder.worktrees == []
