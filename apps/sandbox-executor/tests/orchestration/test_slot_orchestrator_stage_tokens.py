from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from sandbox_executor.cli.commands import _flow_terminal as terminal
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.orchestration.card_moves import COLUMN_READY
from sandbox_executor.orchestration.flow_exit import flow_state_path
from sandbox_executor.orchestration.slot_stage_budgets import BUDGETS_FILE, METRICS_FILE, PARK_FILE
from sandbox_executor.orchestration.stage_metrics import StageMetricsLog
from tests.orchestration.slot_rigs import RecordingMover
from tests.orchestration.test_slot_orchestrator_card_moves import CardMoveRig, _card
from tests.orchestration.test_slot_orchestrator_stage_budgets import _notify_ids, _payload_entry_ids

_SLUG = "stage-tokens"


def _halted_context_over_the_execute_limit(worktree: Path) -> FlowContext:
    context = FlowContext(target_worktree=str(worktree), intent_data={"slug": _SLUG})
    context.token_usage["execute:E-1"] = {"input_tokens": 700, "output_tokens": 200}
    context.token_usage["execute:E-2"] = {"input_tokens": 150, "output_tokens": 50}
    context.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload={}, error="the executor halted"
    )
    return context


def _write_state_through_the_terminal_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    released: list[FlowContext] = []
    monkeypatch.setattr(terminal, "release_flow_work_item", released.append)
    context = _halted_context_over_the_execute_limit(tmp_path / "worktree")
    assert terminal.apply_terminal_gate(context, 1, {}) == 1
    assert len(released) == 1
    written = Path(terminal.state_file_path(context.target_worktree, _SLUG))
    shutil.copyfile(written, flow_state_path(tmp_path / "state", "slot-1"))


def _write_execute_limit(tmp_path: Path) -> None:
    budgets = [{"stage": "execute", "max_tokens": 1000}]
    (tmp_path / "state" / BUDGETS_FILE).write_text(json.dumps(budgets), encoding="utf-8")


def _rows_of(path: Path, **match: object) -> list[dict[str, object]]:
    rows = StageMetricsLog(path).rows()
    return [row for row in rows if all(row.get(key) == value for key, value in match.items())]


def test_a_card_over_its_execute_token_limit_is_parked_and_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mover = RecordingMover()
    orchestrator = CardMoveRig([_card("card-1")], mover=mover).start(tmp_path)
    orchestrator.run_pass()
    _write_execute_limit(tmp_path)
    _write_state_through_the_terminal_gate(tmp_path, monkeypatch)
    payload = orchestrator.run_pass()
    orchestrator.run_pass()
    state_dir = tmp_path / "state"
    assert mover.calls.count(("card-1", COLUMN_READY)) == 1
    assert _notify_ids(tmp_path) == ["budget:card-1"]
    assert not _payload_entry_ids(payload) & {"card-1", "resume:slot-1", "acceptance:slot-1"}
    parks = _rows_of(state_dir / PARK_FILE, kind="budget_park")
    assert [(row["stage"], row["limit_name"], row["spent"]) for row in parks] == [("execute", "tokens", 1100)]
    execute_rows = _rows_of(state_dir / METRICS_FILE, stage="execute")
    assert [(row["tokens_in"], row["tokens_out"]) for row in execute_rows] == [(850, 250)]
