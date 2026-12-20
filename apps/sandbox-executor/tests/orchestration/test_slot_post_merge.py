from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

from sandbox_executor.orchestration.card_moves import EVENT_POST_MERGE, CardMoveResult
from sandbox_executor.orchestration.slot_lifecycle import StageRecord
from sandbox_executor.orchestration.slot_post_merge import AWAITING_FILE, PostMergeRunner
from sandbox_executor.orchestration.slot_table import SlotRow

_ROW = SlotRow(slot_id="slot-1", agent="agent-1", model="model-1", runner_class="local", env_var_names=(), enabled=True)


class _Gh:
    def __init__(self, *states: str, returncode: int = 0) -> None:
        self.states = list(states)
        self.returncode = returncode
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return subprocess.CompletedProcess(list(args), self.returncode, json.dumps({"state": state}), "")


class _Moves:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, float]] = []

    def record(self, event: str, entry_id: str, slot_id: str, timestamp: float) -> CardMoveResult | None:
        self.calls.append((event, entry_id, slot_id, timestamp))
        return None


class _Log:
    def __init__(self) -> None:
        self.records: list[tuple[StageRecord, float]] = []

    def append(self, record: StageRecord, timestamp: float) -> None:
        self.records.append((record, timestamp))


def _runner(tmp_path: Path, gh: _Gh, moves: _Moves, log: _Log) -> PostMergeRunner:
    return PostMergeRunner(gh, moves, log, lambda: 50.0, tmp_path)


def test_an_open_pull_request_records_a_stopped_post_merge_row_and_no_move(tmp_path: Path) -> None:
    gh, moves, log = _Gh("OPEN"), _Moves(), _Log()
    assert _runner(tmp_path, gh, moves, log).after_verified(_ROW, "42", "17") is False
    assert log.records == [
        (StageRecord("slot-1", "42", "post_merge", "agent-1", "model-1", "stopped", "pull request not merged"), 50.0)
    ]
    assert moves.calls == []
    assert gh.calls == [["pr", "view", "17", "--json", "state"]]


def test_a_merged_pull_request_moves_the_card_to_done_and_advances(tmp_path: Path) -> None:
    gh, moves, log = _Gh("MERGED"), _Moves(), _Log()
    assert _runner(tmp_path, gh, moves, log).after_verified(_ROW, "42", "17") is True
    assert moves.calls == [(EVENT_POST_MERGE, "42", "slot-1", 50.0)]
    assert log.records == [(StageRecord("slot-1", "42", "post_merge", "agent-1", "model-1", "advanced"), 50.0)]


def test_a_gh_failure_is_treated_as_not_merged(tmp_path: Path) -> None:
    gh, moves, log = _Gh("MERGED", returncode=1), _Moves(), _Log()
    assert _runner(tmp_path, gh, moves, log).after_verified(_ROW, "42", "17") is False
    assert [record.outcome for record, _ in log.records] == ["stopped"]
    assert moves.calls == []


def test_an_unrecognised_pull_request_reference_never_reaches_gh(tmp_path: Path) -> None:
    gh, moves, log = _Gh("MERGED"), _Moves(), _Log()
    runner = _runner(tmp_path, gh, moves, log)
    assert runner.after_verified(_ROW, "42", "") is False
    assert runner.after_verified(_ROW, "42", "--web") is False
    assert gh.calls == []
    assert runner.after_verified(_ROW, "42", "https://github.com/owner/repo/pull/17") is True


def test_an_awaited_merge_survives_a_new_runner_and_drops_once_it_advances(tmp_path: Path) -> None:
    gh, moves, log = _Gh("OPEN", "OPEN", "MERGED"), _Moves(), _Log()
    assert _runner(tmp_path, gh, moves, log).await_merge(_ROW, "42", "17") is False
    assert "42" in json.loads((tmp_path / AWAITING_FILE).read_text(encoding="utf-8"))
    assert _runner(tmp_path, gh, moves, log).check_awaiting() == ()
    assert _runner(tmp_path, gh, moves, log).check_awaiting() == ("42",)
    assert json.loads((tmp_path / AWAITING_FILE).read_text(encoding="utf-8")) == {}
    assert _runner(tmp_path, gh, moves, log).check_awaiting() == ()
    assert [record.outcome for record, _ in log.records] == ["stopped", "stopped", "advanced"]
    assert {(record.agent, record.model) for record, _ in log.records} == {("agent-1", "model-1")}


def test_the_runner_only_reads_pull_requests(tmp_path: Path) -> None:
    gh, moves, log = _Gh("OPEN", "MERGED"), _Moves(), _Log()
    runner = _runner(tmp_path, gh, moves, log)
    runner.await_merge(_ROW, "42", "17")
    runner.check_awaiting()
    assert gh.calls
    assert all(call[:2] == ["pr", "view"] for call in gh.calls)


def test_a_corrupt_awaiting_file_awaits_nothing(tmp_path: Path) -> None:
    (tmp_path / AWAITING_FILE).write_text("not json", encoding="utf-8")
    assert _runner(tmp_path, _Gh("MERGED"), _Moves(), _Log()).check_awaiting() == ()


class _FailingMoves(_Moves):
    def record(self, event: str, entry_id: str, slot_id: str, timestamp: float) -> CardMoveResult | None:
        super().record(event, entry_id, slot_id, timestamp)
        return CardMoveResult(card_id=entry_id, column="Done", moved=False, cause="budget exhausted")


def test_an_empty_pull_request_reference_is_never_awaited(tmp_path: Path) -> None:
    gh, moves, log = _Gh("MERGED"), _Moves(), _Log()
    runner = _runner(tmp_path, gh, moves, log)
    assert runner.await_merge(_ROW, "42", "") is False
    assert not (tmp_path / AWAITING_FILE).exists()
    assert runner.check_awaiting() == ()
    assert [(record.outcome, record.detail) for record, _ in log.records] == [("stopped", "no pull request reference")]
    assert gh.calls == []


def test_a_failed_done_move_keeps_the_card_awaiting(tmp_path: Path) -> None:
    gh, moves, log = _Gh("MERGED"), _FailingMoves(), _Log()
    runner = _runner(tmp_path, gh, moves, log)
    assert runner.await_merge(_ROW, "42", "17") is False
    assert "42" in json.loads((tmp_path / AWAITING_FILE).read_text(encoding="utf-8"))
    assert [(record.outcome, record.detail) for record, _ in log.records] == [("stopped", "budget exhausted")]
