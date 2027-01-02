from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_terminal as terminal
from sandbox_executor.cli.commands import flow as flow_command
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate
from sandbox_executor.cli.commands._flow_terminal_closing import ready_comment_body
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.limit_wait import BEYOND_WINDOW, LIMIT_WAIT_KEY
from sandbox_executor.flow_completion_notice import ENV_NTFY_SERVER, ENV_NTFY_TOPIC, ENV_NTFY_TOPIC_FILE

from tests.cli.test_flow_terminal_gate import FakeGh, _view_payload

EXECUTION_BRANCH = "I-1797491164-demo/P-1-flow-pr-terminal-gate/E-2-run/_"
_HEAD_SHA = "abc123def456"
_GATE_LINE_PREFIX = "holon flow terminal gate:"
_STATE_KEYS = {
    "status",
    "pr_number",
    "head_sha",
    "stage_reached",
    "consensus",
    "calibration_ev",
    "merge_state",
    "ci",
    "calibration",
    "next_action",
    "stage_token_totals",
    "step_timings",
    "slug",
    "cause",
}


@pytest.fixture(autouse=True)
def _no_ntfy_topic(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (ENV_NTFY_TOPIC, ENV_NTFY_TOPIC_FILE, ENV_NTFY_SERVER):
        monkeypatch.delenv(name, raising=False)


def _parse(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="holon")
    flow_command.register(parser.add_subparsers())
    return parser.parse_args(["flow", "--agent", "antigravity-agent", "--model", "gemini-3.8-flash-medium", *argv])


def _gate_context(worktree: Path, *results: StageResult) -> FlowContext:
    context = FlowContext(
        target_worktree=str(worktree), intent_data={"slug": "gate-cli"}, execution_branch=EXECUTION_BRANCH
    )
    context.stage_results.update({result.stage.value: result for result in results})
    return context


def _pipeline_filling(**results: StageResult):
    def pipeline(context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        for stage, result in results.items():
            context.stage_results[stage] = result
        return {"status": "ok"}

    return pipeline


def _run(
    monkeypatch: pytest.MonkeyPatch,
    args: argparse.Namespace,
    context: FlowContext,
    gh: FakeGh,
    pipeline=None,
) -> int:
    monkeypatch.setattr(flow_command, "apply_terminal_gate", apply_terminal_gate)
    monkeypatch.setattr(flow_command, "_resolve_checkpoint_and_intent", lambda _args: (context, {}, "a", "m"))
    monkeypatch.setattr(flow_command, "_check_skip_push", lambda *_a, **_k: None)
    monkeypatch.setattr(flow_command, "ensure_flow_worktree", lambda *_a, **_k: None)
    monkeypatch.setattr(flow_command, "_check_dry_run_and_preflight", lambda *_a, **_k: None)
    monkeypatch.setattr(flow_command, "redirect_default_branch_target", lambda *_a, **_k: None)
    monkeypatch.setattr(flow_command, "_build_flow_context", lambda *_a, **_k: context)
    monkeypatch.setattr(flow_command.cli, "run_flow_pipeline", pipeline or (lambda **_kwargs: {}))
    monkeypatch.setattr(terminal, "GitHubAdapter", lambda repo, proxy_env=None: GitHubAdapter(repo, proxy_env, run=gh))
    monkeypatch.setattr(terminal, "review_proxy_env", lambda _context: {})
    with pytest.raises(SystemExit) as exited:
        flow_command.run(args)
    return exited.value.code


def _state(tmp_path: Any) -> dict[str, Any]:
    path = tmp_path / ".holon" / "flow" / "state-gate-cli.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _gate_lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return [line for line in capsys.readouterr().err.splitlines() if line.startswith(_GATE_LINE_PREFIX)]


def _comment_body(gh: FakeGh) -> str:
    calls = [call for call in gh.calls if call[1:3] == ["pr", "comment"]]
    assert len(calls) == 1
    return calls[0][calls[0].index("--body") + 1]


def test_a_ready_run_exits_zero_writes_the_state_file_and_posts_the_ready_comment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh()
    code = _run(
        monkeypatch,
        _parse(),
        _gate_context(tmp_path),
        gh,
        _pipeline_filling(
            review=StageResult(
                stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload={"consensus": {"approved": True}}
            ),
            calibrate=StageResult(
                stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS, payload={"calibration_ev": 47.8}
            ),
        ),
    )
    assert code == 0
    state = _state(tmp_path)
    assert set(state) == _STATE_KEYS
    assert state["status"] == "ready"
    assert state["pr_number"] == "42"
    assert state["head_sha"] == _HEAD_SHA
    assert state["stage_reached"] == "calibrate"
    assert state["consensus"] == {"approved": True}
    assert state["calibration_ev"] == 47.8
    assert state["slug"] == "gate-cli"
    assert state["cause"] == ""
    lines = _gate_lines(capsys)
    assert len(lines) == 1
    assert lines[0].endswith("ready")
    body = _comment_body(gh)
    assert "Flow finished" in body
    assert "independent acceptance check is still open: do not merge yet" in body
    assert _HEAD_SHA in body
    assert "supersedes" in body
    assert f"<!-- holon-pr-ready:{_HEAD_SHA} -->" in body


def test_a_finished_flow_held_in_draft_exits_with_the_waiting_code_and_prints_the_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh(view=(0, _view_payload(isDraft=True)))
    code = _run(monkeypatch, _parse(), _gate_context(tmp_path), gh, _pipeline_filling())
    assert code == 4
    state = _state(tmp_path)
    assert state["status"] == "awaiting_independent_check"
    assert state["cause"] == "the pull request is a draft"
    assert "do not merge" in state["next_action"]
    [line] = _gate_lines(capsys)
    assert line.endswith("finished, waits for the independent check: the pull request is a draft")
    assert not [call for call in gh.calls if call[1:3] == ["pr", "comment"]]


def test_a_failed_check_on_a_draft_pull_request_still_exits_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    failed = json.dumps([{"name": "tests", "bucket": "fail", "state": "FAILURE"}])
    gh = FakeGh(view=(0, _view_payload(isDraft=True)), checks=(1, failed))
    assert _run(monkeypatch, _parse(), _gate_context(tmp_path), gh, _pipeline_filling()) == 1
    assert _state(tmp_path)["status"] == "not_ready"


def test_a_conflicting_pull_request_exits_one_with_one_cause_line_and_posts_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh(view=(0, _view_payload(mergeable="CONFLICTING", mergeStateStatus="DIRTY")))
    code = _run(monkeypatch, _parse(), _gate_context(tmp_path), gh)
    assert code == 1
    state = _state(tmp_path)
    assert state["status"] == "not_ready"
    assert "conflicts" in state["cause"]
    lines = _gate_lines(capsys)
    assert len(lines) == 1
    assert "not ready" in lines[0]
    assert not [call for call in gh.calls if call[1:3] == ["pr", "comment"]]


def test_a_pull_request_without_the_calibration_report_exits_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh(diff=(0, "plans/x.md\n"))
    code = _run(monkeypatch, _parse(), _gate_context(tmp_path), gh)
    assert code == 1
    assert "_calibration.md" in _state(tmp_path)["cause"]
    assert len(_gate_lines(capsys)) == 1


def test_json_output_names_the_state_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh()
    _run(monkeypatch, _parse("--json"), _gate_context(tmp_path), gh, _pipeline_filling())
    report = json.loads(capsys.readouterr().out)
    assert report["state_file"] == str(tmp_path / ".holon" / "flow" / "state-gate-cli.json")


def test_the_ready_comment_is_not_posted_again_for_the_same_head_sha(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    already = {"body": ready_comment_body(_HEAD_SHA)}
    gh = FakeGh(view=(0, _view_payload(comments=[already])))
    assert _run(monkeypatch, _parse(), _gate_context(tmp_path), gh) == 0
    assert not [call for call in gh.calls if call[1:3] == ["pr", "comment"]]


def test_a_halted_run_writes_the_state_file_without_calling_github(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    gh = FakeGh()
    context = _gate_context(
        tmp_path,
        StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload={}, error="the executor halted"),
    )
    code = _run(monkeypatch, _parse(), context, gh)
    assert code == 1
    state = _state(tmp_path)
    assert set(state) == _STATE_KEYS
    assert state["status"] == "halted"
    assert state["stage_reached"] == "execute"
    assert "executor halted" in state["cause"]
    assert state["calibration_ev"] is None
    assert gh.calls == []


def test_a_halted_state_records_the_per_stage_token_totals(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    context = _gate_context(
        tmp_path,
        StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload={}, error="the executor halted"),
    )
    context.token_usage["execute:E-1"] = {"input_tokens": 300, "output_tokens": 45}
    assert _run(monkeypatch, _parse(), context, FakeGh()) == 1
    assert _state(tmp_path)["stage_token_totals"] == {"execute": {"tokens_in": 300, "tokens_out": 45}}


def test_a_parked_state_keeps_the_per_stage_token_totals(tmp_path: Any) -> None:
    marker = {"status": BEYOND_WINDOW, "resume_after": "2025-01-01T00:00:00+00:00", "max_wait_seconds": 3600}
    context = _gate_context(
        tmp_path,
        StageResult(
            stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload={LIMIT_WAIT_KEY: marker}, error="out of quota"
        ),
    )
    context.token_usage["execute:E-1"] = {"input_tokens": 300, "output_tokens": 45}
    assert terminal.apply_terminal_gate(context, 3, {}) == 3
    state = _state(tmp_path)
    assert state["status"] == "parked"
    assert state["stage_token_totals"] == {"execute": {"tokens_in": 300, "tokens_out": 45}}


def test_a_failed_ready_comment_warns_and_records_the_error_in_the_state_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh(comment=(1, "gh pr comment failed"))
    code = _run(
        monkeypatch,
        _parse(),
        _gate_context(tmp_path),
        gh,
        _pipeline_filling(
            review=StageResult(
                stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload={"consensus": {"approved": True}}
            ),
        ),
    )
    assert code == 0
    state = _state(tmp_path)
    assert state["status"] == "ready"
    assert "failed" in state["comment_error"]
    warnings = [line for line in capsys.readouterr().err.splitlines() if "terminal gate comment" in line]
    assert len(warnings) == 1


def test_a_limit_parked_run_records_a_parked_state_and_exits_three(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    gh = FakeGh()
    context = _gate_context(
        tmp_path,
        StageResult(
            stage=FlowStage.REVIEW,
            status=StageStatus.FAILED,
            payload={
                LIMIT_WAIT_KEY: {
                    "status": BEYOND_WINDOW,
                    "resume_after": "2025-01-01T00:00:00+00:00",
                    "max_wait_seconds": 3600,
                }
            },
            error="out of quota",
        ),
    )
    code = _run(monkeypatch, _parse(), context, gh)
    assert code == 3
    state = _state(tmp_path)
    assert set(state) == _STATE_KEYS
    assert state["status"] == "parked"
    assert "quota" in state["cause"]
    assert "2025-01-01T00:00:00+00:00" in state["next_action"]
    assert gh.calls == []


def test_the_review_payload_pr_pr_number_is_used_when_consensus_omits_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    gh = FakeGh()
    code = _run(
        monkeypatch,
        _parse(),
        _gate_context(tmp_path),
        gh,
        _pipeline_filling(
            review=StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.APPROVED,
                payload={"consensus": {"approved": True}, "pr": {"pr_number": 77}},
            ),
        ),
    )
    assert code == 0
    assert gh.calls[0][1:4] == ["pr", "view", "77"]


def test_the_gate_adapter_is_built_once_with_the_review_proxy_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    gh = FakeGh()
    seen: list[Any] = []

    def _adapter(repo: str, proxy_env: dict[str, str] | None = None) -> GitHubAdapter:
        seen.append(proxy_env)
        return GitHubAdapter(repo, proxy_env, run=gh)

    monkeypatch.setattr(terminal, "review_proxy_env", lambda _context: {"HTTPS_PROXY": "http://proxy:3128"})
    monkeypatch.setattr(terminal, "GitHubAdapter", _adapter)
    context = _gate_context(
        tmp_path,
        StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload={"consensus": {"approved": True}}),
    )
    assert terminal.apply_terminal_gate(context, 0, {}) == 0
    assert seen == [{"HTTPS_PROXY": "http://proxy:3128"}]


def test_a_handler_namespace_without_a_dry_run_attribute_counts_as_not_a_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    gh = FakeGh()
    args = argparse.Namespace(json=False, from_stage=None, checkpoint=None)
    assert _run(monkeypatch, args, _gate_context(tmp_path), gh) == 0
    assert _state(tmp_path)["status"] == "ready"
