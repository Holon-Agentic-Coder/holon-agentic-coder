from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import acceptance_request
from sandbox_executor.entrypoint import acceptance_check as entrypoint_check
from sandbox_executor.entrypoint.review_loop_resolver import ResolverTurnError
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.loop import _run_engine_review_loop
from sandbox_executor.flow.stages import review as review_stage
from sandbox_executor.flow.stages.review_step_down import next_review_step_down
from sandbox_executor.quota_park import PARKED_QUOTA, PAYLOAD_KEY, QuotaStop, review_quota_stop

from tests.flow.review.test_acceptance_check import LoopSetup, ScriptedCheck, run_loop
from tests.flow.review.test_acceptance_resume import _approved_context, _fake_github, _init_repo


def _entrypoint_quota_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reset_at: datetime) -> Any:
    def _reply(head_sha: str, criteria: list[str]) -> dict[str, Any]:
        req_file = tmp_path / "req.json"
        res_file = tmp_path / "res.json"
        req_file.write_text(json.dumps(acceptance_request(criteria, "+code\n", head_sha)), encoding="utf-8")

        def _raise_quota(*_a: object, **_k: object) -> None:
            raise ResolverTurnError(
                "usage limit reached",
                quota_stop=QuotaStop(reset_at=reset_at),
                quota_cause="usage limit reached",
            )

        monkeypatch.setattr(entrypoint_check, "run_budgeted_turn", _raise_quota)
        args = argparse.Namespace(acceptance_request_file=str(req_file), result_file=str(res_file))
        entrypoint_check.run(args, str(tmp_path), "fake-agent", "fake-model", "flow-demo")
        return json.loads(res_file.read_text(encoding="utf-8"))

    return _reply


def test_acceptance_check_quota_stop_parks_review_stage_not_code_defect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_at = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    check = ScriptedCheck(_entrypoint_quota_reply(tmp_path, monkeypatch, reset_at))
    loop_res, ctx = run_loop(tmp_path, check, LoopSetup(max_iterations=2))

    assert loop_res["consensus"]["approved"] is False
    assert loop_res["consensus"]["halt_kind"] == "resourcing"
    assert loop_res["consensus"]["halt_kind"] != "code_defect"
    found = review_quota_stop(loop_res["reviewers"])
    assert found is not None
    assert found[1].reset_at == reset_at

    monkeypatch.setattr(review_stage, "_prepare_review_worktree", lambda *_a, **_k: None)
    monkeypatch.setattr(review_stage, "_consult_review_heuristics", lambda *_a, **_k: [])
    monkeypatch.setattr(review_stage, "_compute_diff_summary", lambda *_a, **_k: {"files_changed": 1})
    monkeypatch.setattr(review_stage, "_run_engine_review_loop", lambda *_a, **_k: loop_res)
    monkeypatch.setattr(review_stage, "next_review_step_down", lambda *_a, **_k: None)
    monkeypatch.setattr(review_stage, "_close_review_stage", lambda *_a, **_k: None)

    stage_result = review_stage.run_review_stage(ctx)

    assert stage_result.payload[PAYLOAD_KEY]["status"] == PARKED_QUOTA
    assert stage_result.payload["consensus"]["halt_kind"] == "resourcing"


def test_acceptance_check_quota_stop_triggers_step_down_when_fallback_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_at = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    check = ScriptedCheck(_entrypoint_quota_reply(tmp_path, monkeypatch, reset_at))
    loop_res, ctx = run_loop(tmp_path, check, LoopSetup(max_iterations=2))
    ctx.review_iterations_done = 0
    ctx.max_review_iterations = 3
    monkeypatch.setattr(
        "sandbox_executor.flow.stages.review_step_down.step_down_for_quota",
        lambda _ctx, runner, _stop: {"from": runner.model, "to": "fallback-model"},
    )

    step = next_review_step_down(ctx, loop_res)

    assert step == {"from": "fake-model", "to": "fallback-model"}


def test_standalone_resume_quota_stop_marks_resourcing_and_attaches_failed_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _init_repo(tmp_path)
    criteria = ["Add `feature.py`"]
    context = _approved_context(repo, head, record=None, iterations_done=3, max_iterations=3)
    reset_at = datetime(2026, 12, 26, 11, 0, tzinfo=UTC)
    quota_reply = _entrypoint_quota_reply(tmp_path, monkeypatch, reset_at)

    def _check(_ctx: FlowContext, target: Any, asked: list[str], _base: str) -> dict[str, Any]:
        return quota_reply(target.head_sha, asked)

    result = _run_engine_review_loop(context, github=_fake_github(repo, criteria), run_acceptance_check_fn=_check)

    assert result["approved"] is False
    assert result["consensus"]["halt_kind"] == "resourcing"
    found = review_quota_stop(result["reviewers"])
    assert found is not None
    assert found[1].reset_at == reset_at
