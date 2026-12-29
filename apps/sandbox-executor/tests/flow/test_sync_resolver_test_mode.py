from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import calibration_follow_up, cli
from sandbox_executor.cli.commands import calibrate as calibrate_cmd
from sandbox_executor.cli.commands import review as review_cmd
from sandbox_executor.entrypoint import conflict_resolver, review_loop
from sandbox_executor.entrypoint.review_loop_args import build_parser
from sandbox_executor.flow import calibrate_target_sync, end_of_flow_sync, target_sync_hooks
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.review import cli as review_cli
from sandbox_executor.flow.target_sync_result import SyncBoundary, SyncRequest, SyncResult

from tests.flow_repo_templates import FlowCommit, build_flow_history
from tests.ledger_conflict_repos import FLOW_BRANCH

LEDGER = "holon-knowledge/ledger/executions.jsonl"
APP = "src/pkg/app.py"
TEST_APP = "tests/test_app.py"
DOCS = "docs/guide.md"


def _install_fake_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    log_file = tmp_path / "uv_calls.jsonl"
    uv_script = bin_dir / "uv"
    uv_script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"with open({str(log_file)!r}, 'a', encoding='utf-8') as handle:\n"
        "    handle.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    uv_script.chmod(uv_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    return log_file


def _read_uv_calls(log_file: Path) -> list[list[str]]:
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]


def _conflicted_worktree(tmp_path: Path, conflict_path: str = APP, include_test: bool = True) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    base_files = {
        LEDGER: json.dumps({"execution_id": "E-base"}) + "\n",
        conflict_path: "base = 0\n",
        ".gitignore": "tmp/\n",
    }
    if include_test:
        base_files[TEST_APP] = "from pkg.app import *\n"
    commits = [
        FlowCommit("main", {conflict_path: "theirs = 2\n"}, "target change"),
        FlowCommit(FLOW_BRANCH, {conflict_path: "ours = 1\n"}, "flow change"),
    ]
    return build_flow_history(tmp_path, base_files, commits).work


def _real_resolver_dispatcher(monkeypatch: pytest.MonkeyPatch, conflict_path: str) -> Callable[..., int]:
    def fake_agent_turn(repo_dir: str, _runner: str, _model: str, _prompt: str, **_kwargs: Any) -> None:
        (Path(repo_dir) / conflict_path).write_text("ours = 1\ntheirs = 2\n", encoding="utf-8")
        return None

    monkeypatch.setattr(conflict_resolver, "run_agent_turn", fake_agent_turn)

    def dispatch(
        role: str,
        runner: str,
        model: str,
        _positional_args: list[str],
        **kwargs: Any,
    ) -> int:
        assert role == "conflict-resolver"
        result_file = str(kwargs["result_file"])
        target_worktree = str(kwargs["target_worktree"])
        return conflict_resolver.main(
            [result_file, runner, model, "--result-file", result_file, "--workspace", target_worktree]
        )

    return dispatch


def _make_context(
    work: Path,
    dispatcher: Callable[..., int],
    *,
    targeted_execute: bool,
    targeted_review: bool,
) -> FlowContext:
    return FlowContext(
        target_worktree=str(work),
        intent_data={"intent_id": "I-1", "slug": "sync-mode", "target_branch": "main"},
        intent_branch=FLOW_BRANCH,
        plan_branch=FLOW_BRANCH,
        execution_branch=FLOW_BRANCH,
        agent="codex-agent",
        model="gpt-5-codex",
        dispatcher=dispatcher,
        token_reduce=False,
        targeted_execute_tests=targeted_execute,
        targeted_review_tests=targeted_review,
    )


@pytest.mark.parametrize(
    ("targeted_execute", "targeted_review", "expected"),
    [
        (
            True,
            True,
            {
                FlowStage.INTENT: True,
                FlowStage.PLAN: True,
                FlowStage.EXECUTE: True,
                FlowStage.REVIEW: True,
                FlowStage.CALIBRATE: True,
                FlowStage.COMPLETED: True,
            },
        ),
        (
            True,
            False,
            {
                FlowStage.INTENT: True,
                FlowStage.PLAN: True,
                FlowStage.EXECUTE: True,
                FlowStage.REVIEW: False,
                FlowStage.CALIBRATE: True,
                FlowStage.COMPLETED: True,
            },
        ),
        (
            False,
            True,
            {
                FlowStage.INTENT: True,
                FlowStage.PLAN: True,
                FlowStage.EXECUTE: False,
                FlowStage.REVIEW: True,
                FlowStage.CALIBRATE: True,
                FlowStage.COMPLETED: True,
            },
        ),
        (
            False,
            False,
            {
                FlowStage.INTENT: False,
                FlowStage.PLAN: False,
                FlowStage.EXECUTE: False,
                FlowStage.REVIEW: False,
                FlowStage.CALIBRATE: False,
                FlowStage.COMPLETED: False,
            },
        ),
    ],
)
def test_targeted_tests_for_uses_targeted_for_switchless_stages_unless_both_full(
    targeted_execute: bool, targeted_review: bool, expected: dict[FlowStage, bool]
) -> None:
    context = FlowContext(
        token_reduce=False,
        targeted_execute_tests=targeted_execute,
        targeted_review_tests=targeted_review,
    )

    for stage, want in expected.items():
        assert context.targeted_tests_for(stage) is want
        assert context.targeted_tests_for(stage.value) is want


@pytest.mark.parametrize("sync_kind", ["intent", "plan", "calibrate", "flow_end"])
def test_default_targeted_sync_runs_no_full_suite_through_real_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sync_kind: str
) -> None:
    uv_log = _install_fake_uv(tmp_path, monkeypatch)
    work = _conflicted_worktree(tmp_path / "repo")
    dispatcher = _real_resolver_dispatcher(monkeypatch, APP)
    context = _make_context(work, dispatcher, targeted_execute=True, targeted_review=True)

    if sync_kind == "intent":
        failure = target_sync_hooks.at_stage_boundary(context, FlowStage.INTENT, SyncBoundary.STAGE_START)
        assert failure is None
    elif sync_kind == "plan":
        failure = target_sync_hooks.at_stage_boundary(context, FlowStage.PLAN, SyncBoundary.STAGE_START)
        assert failure is None
    elif sync_kind == "calibrate":
        result, _target = calibrate_target_sync._run_calibrate_sync(context)
        assert result.status == "merged"
    else:
        result = end_of_flow_sync._run_flow_end_sync(context, FLOW_BRANCH, "main", 1, end_of_flow_sync.EndOfFlowSeams())
        assert result.status == "merged"

    calls = _read_uv_calls(uv_log)
    assert ["run", "task", "lint"] in calls
    assert ["run", "task", "test"] not in calls
    assert any(call[:3] == ["run", "pytest", "-m"] and TEST_APP in call for call in calls)


def test_default_targeted_sync_with_empty_selection_runs_lint_only_and_no_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uv_log = _install_fake_uv(tmp_path, monkeypatch)
    work = _conflicted_worktree(tmp_path / "repo", conflict_path=DOCS, include_test=False)
    dispatcher = _real_resolver_dispatcher(monkeypatch, DOCS)
    context = _make_context(work, dispatcher, targeted_execute=True, targeted_review=True)

    result, _target = calibrate_target_sync._run_calibrate_sync(context)

    assert result.status == "merged"
    calls = _read_uv_calls(uv_log)
    assert calls == [["run", "task", "lint"]]


@pytest.mark.parametrize("sync_kind", ["calibrate", "flow_end"])
def test_explicit_full_mode_sync_runs_full_suite_through_real_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sync_kind: str
) -> None:
    uv_log = _install_fake_uv(tmp_path, monkeypatch)
    work = _conflicted_worktree(tmp_path / "repo")
    dispatcher = _real_resolver_dispatcher(monkeypatch, APP)
    context = _make_context(work, dispatcher, targeted_execute=False, targeted_review=False)

    if sync_kind == "calibrate":
        result, _target = calibrate_target_sync._run_calibrate_sync(context)
        assert result.status == "merged"
    else:
        result = end_of_flow_sync._run_flow_end_sync(context, FLOW_BRANCH, "main", 1, end_of_flow_sync.EndOfFlowSeams())
        assert result.status == "merged"

    calls = _read_uv_calls(uv_log)
    assert ["run", "task", "lint"] in calls
    assert ["run", "task", "test"] in calls


def test_standalone_review_cli_sets_targeted_mode_on_flow_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[FlowContext] = []

    def fake_review_loop(*, context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        captured.append(context)
        return {
            "approved": True,
            "consensus": {"status": "approved", "approved": True, "iterations": 1},
            "ci_checks": {},
        }

    monkeypatch.setattr(review_cli, "run_review_loop", fake_review_loop)
    monkeypatch.setattr(review_cli, "_push_deferred_ledger_commits", lambda _ctx: None)
    args = SimpleNamespace(target_worktree=str(tmp_path), target=FLOW_BRANCH, dry_run=True, json=True)

    review_cli.run_review_loop_cli(args)
    assert len(captured) == 1
    assert (captured[0].targeted_execute_tests, captured[0].targeted_review_tests) == (True, True)
    assert captured[0].targeted_tests_for(FlowStage.REVIEW) is True
    assert captured[0].targeted_tests_for(FlowStage.CALIBRATE) is True


def test_standalone_review_in_the_container_builds_a_targeted_review_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[tuple[str, list[str]]] = []

    def fake_container(role: str, _image: str, container_args: list[str], **_kwargs: Any) -> int:
        launched.append((role, container_args))
        return 0

    for name in ("HOLON_ROLE", "HOLON_IN_SANDBOX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli, "run_docker_container", fake_container)
    monkeypatch.setattr(cli, "detect_holon_coherence", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(review_cmd, "default_branch_worktree_allowed", lambda *_args: True)
    monkeypatch.setattr(review_cmd, "_container_review_worktree", lambda _args: str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["holon", "review", FLOW_BRANCH, "--agent=codex", "--model=m"])

    with pytest.raises(SystemExit) as exited:
        cli.main()

    assert exited.value.code == 0
    [(role, container_args)] = launched
    assert role == "review-loop"
    parsed = build_parser().parse_args(container_args)
    context = review_loop._build_review_context(parsed, str(tmp_path), FLOW_BRANCH, "codex", "m")
    assert context.targeted_review_tests is True
    assert context.targeted_tests_for(FlowStage.REVIEW) is True


def test_standalone_calibrate_cli_sets_targeted_mode_on_flow_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[FlowContext] = []

    def fake_stage5(context: FlowContext, *_args: Any) -> Any:
        captured.append(context)
        return SimpleNamespace(report_dict={}, reconciliation={"status": "ok", "verdict": "approved"})

    monkeypatch.setattr(calibrate_cmd, "run_stage5", fake_stage5)
    monkeypatch.setattr(calibrate_cmd, "resolve_execution_verdict", lambda *_a: None)
    args = argparse.Namespace(
        target_worktree=str(tmp_path), execution_branch=FLOW_BRANCH, skip_commit=False, report_only=True
    )

    calibrate_cmd._run_stage5(args)

    assert len(captured) == 1
    assert (captured[0].targeted_execute_tests, captured[0].targeted_review_tests) == (True, True)
    assert captured[0].targeted_tests_for(FlowStage.CALIBRATE) is True


def test_standalone_follow_up_stage5_sets_targeted_mode_on_flow_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[FlowContext] = []

    def fake_stage5(context: FlowContext, *_args: Any) -> Any:
        captured.append(context)
        return SimpleNamespace(report_dict={})

    monkeypatch.setattr(calibration_follow_up, "run_stage5", fake_stage5)
    monkeypatch.setattr(calibration_follow_up, "resolve_execution_verdict", lambda *_a: None)

    calibration_follow_up.run_standalone_stage5(FLOW_BRANCH, str(tmp_path), "a" * 40)

    assert len(captured) == 1
    assert (captured[0].targeted_execute_tests, captured[0].targeted_review_tests) == (True, True)
    assert captured[0].targeted_tests_for(FlowStage.CALIBRATE) is True


def test_end_of_flow_sync_request_carries_targeted_code_resolver_when_flow_is_targeted(tmp_path: Path) -> None:
    captured: list[SyncRequest] = []

    def fake_sync(request: SyncRequest) -> SyncResult:
        captured.append(request)
        return SyncResult("unchanged", "", "", "")

    context = FlowContext(
        target_worktree=str(tmp_path),
        execution_branch=FLOW_BRANCH,
        token_reduce=False,
        targeted_execute_tests=True,
        targeted_review_tests=True,
    )
    seams = end_of_flow_sync.EndOfFlowSeams(sync_runner=fake_sync)

    end_of_flow_sync._run_flow_end_sync(context, FLOW_BRANCH, "main", 1, seams)

    assert len(captured) == 1
    assert getattr(captured[0].code_resolver, "targeted_tests", None) is True
