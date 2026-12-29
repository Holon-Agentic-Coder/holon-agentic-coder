from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.ensemble import _ensemble_iteration
from sandbox_executor.flow.review.resolver import ResolverInput, _dispatch_review_resolver
from sandbox_executor.flow.review.resolver_step_down import _adopt_container_step_downs
from sandbox_executor.resolver_result import RESOLVER_RESULT_MARKER
from sandbox_executor.review_target import ReviewTarget

from tests.review_fakes import FakeEnsemble, fake_review_request

_EXHAUSTED = "claude-fable-5-2"
_REPLACEMENT = "claude-opus-5-5"
_HEAD_SHA = "a" * 40
_STEP_DOWN: dict[str, Any] = {
    "exhausted_agent": "claude-agent",
    "exhausted_model": _EXHAUSTED,
    "reset_at": None,
    "resume_after": None,
    "replacement_model": _REPLACEMENT,
    "recorded_at": "2026-12-09T02:25:16Z",
}
_HELD_LINE = (
    f"Quota step-down held: the resolver left {_EXHAUSTED} for {_REPLACEMENT}; "
    f"later dispatches of this flow use {_REPLACEMENT}."
)
_TARGET = ReviewTarget(raw="b", head_branch="b", head_sha=_HEAD_SHA)
_exhausted_model_context = partial(FlowContext, agent="claude-agent", model=_EXHAUSTED, skip_push=True)


def _dispatch_with_result(
    monkeypatch: pytest.MonkeyPatch, ctx: FlowContext, payload: dict[str, Any], exit_code: int = 0
) -> None:
    def fake_dispatch(_context: FlowContext, _role: str, _args: list[str], **kwargs: Any) -> int:
        result = {RESOLVER_RESULT_MARKER: True, "dispositions": [], "head_sha": _HEAD_SHA, **payload}
        Path(kwargs["result_file"]).write_text(json.dumps(result), encoding="utf-8")
        return exit_code

    monkeypatch.setattr("sandbox_executor.flow.review.resolver._dispatch_role", fake_dispatch)
    monkeypatch.setattr(
        "sandbox_executor.flow.review.resolver._build_resolver_container_payload", lambda *_args, **_kwargs: {}
    )
    _dispatch_review_resolver(ctx, _TARGET, 1, ResolverInput(findings=[]))


def _held_logs(ctx: FlowContext) -> list[str]:
    return [line for line in ctx.logs if "Quota step-down held" in line]


def test_resolver_step_down_moves_the_flow_model_to_the_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _exhausted_model_context(target_worktree=str(tmp_path))
    _dispatch_with_result(monkeypatch, ctx, {"model_step_downs": [_STEP_DOWN]})

    assert ctx.model == _REPLACEMENT
    assert ctx.review_state["model_step_downs"] == [_STEP_DOWN]
    assert any(line.endswith(_HELD_LINE) for line in ctx.logs)


def test_failed_resolver_pass_still_hands_over_its_step_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _exhausted_model_context(target_worktree=str(tmp_path))
    _dispatch_with_result(monkeypatch, ctx, {"model_step_downs": [_STEP_DOWN], "error": "quota"}, exit_code=1)

    assert ctx.model == _REPLACEMENT


def test_next_review_iteration_runs_the_ensemble_on_the_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _exhausted_model_context(target_worktree=str(tmp_path))
    _dispatch_with_result(monkeypatch, ctx, {"model_step_downs": [_STEP_DOWN]})
    monkeypatch.setattr("sandbox_executor.flow.review.ensemble.scoped_review_request", lambda *_args: None)
    monkeypatch.setattr("sandbox_executor.flow.review.ensemble._review_base_ref", lambda *_args: "main")
    monkeypatch.setattr("sandbox_executor.flow.review.ensemble.build_review_request", fake_review_request)
    ensemble = FakeEnsemble()

    _reviewers, error = _ensemble_iteration(ctx, _TARGET, "main", 2, ("T", "B"), ensemble, 1)

    assert error is None
    assert ensemble.calls[0]["model"] == _REPLACEMENT


def test_checkpoint_round_trip_keeps_the_held_step_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _exhausted_model_context(target_worktree=str(tmp_path))
    _dispatch_with_result(monkeypatch, ctx, {"model_step_downs": [_STEP_DOWN]})

    resumed = FlowContext.from_dict(ctx.to_dict())

    assert resumed.model == _REPLACEMENT
    assert resumed.review_state["model_step_downs"] == [_STEP_DOWN]


def test_chained_step_downs_end_on_the_last_replacement(tmp_path: Path) -> None:
    ctx = _exhausted_model_context(target_worktree=str(tmp_path))
    second = {**_STEP_DOWN, "exhausted_model": _REPLACEMENT, "replacement_model": "claude-sonnet-5-5"}

    _adopt_container_step_downs(ctx, {"model_step_downs": [_STEP_DOWN, second]})

    assert ctx.model == "claude-sonnet-5-5"
    assert ctx.review_state["model_step_downs"] == [_STEP_DOWN, second]


@pytest.mark.parametrize(
    "data",
    [
        pytest.param({"model_step_downs": [{**_STEP_DOWN, "exhausted_agent": "antigravity-agent"}]}, id="other-runner"),
        pytest.param({"model_step_downs": [{**_STEP_DOWN, "exhausted_model": "claude-sonnet-5-5"}]}, id="other-model"),
        pytest.param({}, id="no-key"),
        pytest.param({"model_step_downs": _STEP_DOWN}, id="not-a-list"),
        pytest.param(
            {"model_step_downs": [{k: v for k, v in _STEP_DOWN.items() if k != "replacement_model"}]},
            id="no-replacement",
        ),
        pytest.param({"model_step_downs": ["claude-opus-5-5"]}, id="not-a-mapping"),
    ],
)
def test_unrelated_or_malformed_step_downs_leave_the_flow_model(tmp_path: Path, data: dict[str, Any]) -> None:
    ctx = _exhausted_model_context(target_worktree=str(tmp_path))

    _adopt_container_step_downs(ctx, data)

    assert ctx.model == _EXHAUSTED
    assert "model_step_downs" not in ctx.review_state
    assert _held_logs(ctx) == []


def test_resolver_result_without_step_downs_leaves_the_flow_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _exhausted_model_context(target_worktree=str(tmp_path))
    _dispatch_with_result(monkeypatch, ctx, {})

    assert ctx.model == _EXHAUSTED
    assert _held_logs(ctx) == []
