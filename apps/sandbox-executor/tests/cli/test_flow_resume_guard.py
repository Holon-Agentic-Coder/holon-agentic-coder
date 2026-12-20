from __future__ import annotations

import argparse
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands import flow as flow_cmd
from sandbox_executor.cli.commands._flow_resume import apply_run_switches
from sandbox_executor.cli.commands._flow_resume_guard import (
    PrMergeStopped,
    PrMergeStopResult,
    PrWatchHooks,
    choose_resume_stage,
    pr_merge_or_queued_state,
    seed_last_reviewed_head,
    watch_pr_while_running,
)
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.review.approval_coverage import SAME_FINGERPRINT, ApprovalCoverage
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.delta_review import decide_review_mode


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_feature_repo(tmp_path: Path) -> tuple[Path, str]:
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], capture_output=True, text=True, check=True)
    subprocess.run(["git", "clone", str(origin), str(repo)], capture_output=True, text=True, check=True)
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "push", "-u", "origin", "main")
    _git(repo, "checkout", "-b", "feature")
    (repo / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-m", "add feature")
    _git(repo, "push", "-u", "origin", "feature")
    return repo, _git(repo, "rev-parse", "HEAD")


def _resume_args(**overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "checkpoint": "checkpoint.json",
        "from_stage": FlowStage.REVIEW.value,
        "dry_run": False,
        "skip_push": False,
        "skip_calibrate": False,
        "allow_overlap": False,
        "intent_file": None,
        "json": False,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _approved_context(repo: Path, approved_head: str, fingerprint: str | None) -> FlowContext:
    context = FlowContext(
        intent_data={"slug": "resume-guard", "target_branch": "main"},
        target_worktree=str(repo),
        execution_branch="feature",
    )
    context.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.SUCCESS,
        payload={
            "consensus": {
                "approved": True,
                "target_commit": approved_head,
                "approval_fingerprint": fingerprint,
                "base_branch": "main",
            }
        },
    )
    return context


def test_merge_of_main_only_head_switches_review_resume_to_calibrate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, approved_head = _init_feature_repo(tmp_path)
    fingerprint = approval_fingerprint_of(str(repo), approved_head, "main")
    assert fingerprint is not None
    context = _approved_context(repo, approved_head, fingerprint)

    _git(repo, "checkout", "main")
    (repo / "unrelated.txt").write_text("main advance\n", encoding="utf-8")
    _git(repo, "add", "unrelated.txt")
    _git(repo, "commit", "-m", "advance main")
    _git(repo, "push", "origin", "main")

    _git(repo, "checkout", "feature")
    _git(repo, "merge", "--no-ff", "origin/main", "-m", "merge main")
    _git(repo, "push", "origin", "feature")
    merged_head = _git(repo, "rev-parse", "HEAD")
    assert merged_head != approved_head

    args = _resume_args()
    apply_run_switches(context, args)

    assert args.from_stage == FlowStage.CALIBRATE.value
    assert args.from_stage != FlowStage.REVIEW.value
    stderr = capsys.readouterr().err
    assert FlowStage.CALIBRATE.value in stderr
    assert merged_head[:12] in stderr
    assert SAME_FINGERPRINT in stderr
    assert fingerprint in stderr
    assert any(SAME_FINGERPRINT in line for line in context.logs)


def test_changed_fingerprint_keeps_review_stage(tmp_path: Path) -> None:
    repo, approved_head = _init_feature_repo(tmp_path)
    fingerprint = approval_fingerprint_of(str(repo), approved_head, "main")
    assert fingerprint is not None
    context = _approved_context(repo, approved_head, fingerprint)

    (repo / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-m", "change feature")
    _git(repo, "push", "origin", "feature")

    args = _resume_args()
    apply_run_switches(context, args)
    assert args.from_stage == FlowStage.REVIEW.value


def test_choose_resume_stage_fails_open_and_ignores_fresh_or_dry_run() -> None:
    context = FlowContext(intent_data={"slug": "x"}, execution_branch="feature")

    def _covered(_ctx: Any, _repo: str, _head: str) -> ApprovalCoverage:
        return ApprovalCoverage(True, SAME_FINGERPRINT, "pf2:abc")

    fresh_args = _resume_args(checkpoint=None)
    assert choose_resume_stage(fresh_args, context, head_reader=lambda _r, _b: "abc1234", coverage_fn=_covered) == (
        FlowStage.REVIEW.value,
        None,
    )

    dry_args = _resume_args(dry_run=True)
    assert choose_resume_stage(dry_args, context, head_reader=lambda _r, _b: "abc1234", coverage_fn=_covered) == (
        FlowStage.REVIEW.value,
        None,
    )

    def _boom(*_args: Any) -> Any:
        raise RuntimeError("boom")

    args = _resume_args()
    assert choose_resume_stage(args, context, head_reader=_boom, coverage_fn=_covered) == (FlowStage.REVIEW.value, None)
    assert choose_resume_stage(args, context, head_reader=lambda _r, _b: "abc1234", coverage_fn=_boom) == (
        FlowStage.REVIEW.value,
        None,
    )
    assert args.from_stage == FlowStage.REVIEW.value


@pytest.mark.parametrize(
    ("returncode", "stdout", "expected"),
    [
        (0, json.dumps({"state": "MERGED", "mergeQueueEntry": None}), "merged"),
        (0, json.dumps({"state": "OPEN", "mergeQueueEntry": {"position": 1}}), "queued"),
        (0, json.dumps({"state": "OPEN", "mergeQueueEntry": None}), None),
        (0, json.dumps({"state": "OPEN", "mergeQueueEntry": {}}), None),
        (1, "", None),
        (0, "not-json", None),
    ],
)
def test_pr_merge_or_queued_state_parsing_and_fail_open(
    returncode: int,
    stdout: str,
    expected: str | None,
) -> None:
    def _runner(*_a: Any, **_kw: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=returncode, stdout=stdout)

    assert pr_merge_or_queued_state(".", "feature", gh_runner=_runner) == expected

    def _raising_runner(*_a: Any, **_kw: Any) -> Any:
        raise OSError("gh failed")

    assert pr_merge_or_queued_state(".", "feature", gh_runner=_raising_runner) is None


@pytest.mark.parametrize("pr_state", ["merged", "queued"])
def test_watch_pr_pre_run_stop_reaps_and_preserves_worktree(tmp_path: Path, pr_state: str) -> None:
    sentinel = tmp_path / "worktree-sentinel.txt"
    sentinel.write_text("untouched\n", encoding="utf-8")
    events: list[str] = []
    entered_body = False
    hooks = PrWatchHooks(
        state_reader=lambda _repo, _branch: pr_state,
        reap_fn=lambda: events.append("reap"),
        wait_fn=lambda: events.append("wait"),
        on_stop=lambda res: events.append(f"on_stop:{res.state}"),
    )

    with (
        pytest.raises(PrMergeStopped) as exc_info,
        watch_pr_while_running(str(tmp_path), "feature", poll_seconds=0.05, hooks=hooks),
    ):
        entered_body = True

    assert not entered_body
    assert exc_info.value.result == PrMergeStopResult(state=pr_state, branch="feature", reaped=True)
    assert events == ["reap", "wait", f"on_stop:{pr_state}"]
    assert sentinel.read_text(encoding="utf-8") == "untouched\n"


def test_watch_pr_mid_run_merged_reaps_and_stops_cleanly(tmp_path: Path) -> None:
    sentinel = tmp_path / "worktree-sentinel.txt"
    sentinel.write_text("untouched\n", encoding="utf-8")
    events: list[str] = []
    stopped_event = threading.Event()
    polls = iter([None, "merged"])

    def _state_reader(_repo: str, _branch: str) -> str | None:
        return next(polls, "merged")

    def _on_stop(res: PrMergeStopResult) -> None:
        events.append(f"on_stop:{res.state}")
        stopped_event.set()

    hooks = PrWatchHooks(
        state_reader=_state_reader,
        reap_fn=lambda: events.append("reap"),
        wait_fn=lambda: events.append("wait"),
        on_stop=_on_stop,
    )

    with (
        pytest.raises(PrMergeStopped) as exc_info,
        watch_pr_while_running(str(tmp_path), "feature-mid", poll_seconds=0.02, hooks=hooks),
    ):
        assert stopped_event.wait(timeout=5.0)

    assert exc_info.value.result == PrMergeStopResult(state="merged", branch="feature-mid", reaped=True)
    assert events == ["reap", "wait", "on_stop:merged"]
    assert sentinel.read_text(encoding="utf-8") == "untouched\n"
    assert not any(t.name == "holon-pr-watch-feature-mid" and t.is_alive() for t in threading.enumerate())


def test_run_pipeline_and_report_returns_zero_on_pr_merge_stopped(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    context = FlowContext(
        intent_data={"slug": "resume-guard"},
        target_worktree=str(tmp_path),
        execution_branch="feature",
    )
    args = _resume_args()
    pipeline_called = False

    def _fail_if_called(**_kwargs: Any) -> dict[str, Any]:
        nonlocal pipeline_called
        pipeline_called = True
        return {}

    monkeypatch.setattr(flow_cmd.cli, "run_flow_pipeline", _fail_if_called)
    monkeypatch.setattr(
        "sandbox_executor.cli.commands._flow_resume_guard.pr_merge_or_queued_state",
        lambda _repo, _branch, **_kw: "merged",
    )
    reaped = False

    def _fake_reap() -> None:
        nonlocal reaped
        reaped = True

    monkeypatch.setattr("sandbox_executor.cli.commands._flow_resume_guard.reap_flow_run", _fake_reap)

    exit_code = flow_cmd._run_pipeline_and_report(args, context)

    assert exit_code == 0
    assert reaped is True
    assert pipeline_called is False
    assert "merged" in capsys.readouterr().err


def test_seed_last_reviewed_head_recovers_from_diff_gate_for_delta_mode(tmp_path: Path) -> None:
    repo, base_head = _init_feature_repo(tmp_path)
    (repo / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-m", "small follow-up")
    new_head = _git(repo, "rev-parse", "HEAD")

    context = FlowContext(
        intent_data={"slug": "delta-seed", "target_branch": "main"},
        target_worktree=str(repo),
        execution_branch="feature",
        review_state={"gates": {"diff": {"approved": True, "reviewed_head": base_head}}},
    )
    apply_run_switches(context, _resume_args(from_stage=FlowStage.REVIEW.value))

    decision = decide_review_mode(context, str(repo), new_head)
    assert decision.mode == "scoped"
    assert decision.reason != "last reviewed head unknown"
    assert context.review_state["delta"]["last_reviewed_head"] == base_head
    assert context.review_state["delta"]["anchor_head"] == base_head
    assert context.review_state["delta"]["scoped_chain"] == 0
    assert context.review_state["delta"]["last_critical"] is False


def test_seed_last_reviewed_head_consensus_unapproved_and_last_critical_preserved(tmp_path: Path) -> None:
    repo, base_head = _init_feature_repo(tmp_path)
    (repo / "feature.py").write_text("VALUE = 3\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-m", "follow-up")
    new_head = _git(repo, "rev-parse", "HEAD")

    consensus_ctx = _approved_context(repo, base_head, None)
    assert seed_last_reviewed_head(consensus_ctx) == base_head
    decision = decide_review_mode(consensus_ctx, str(repo), new_head)
    assert decision.mode == "scoped"
    assert decision.reason != "last reviewed head unknown"

    unapproved_ctx = FlowContext(
        intent_data={"slug": "unapproved"},
        review_state={"gates": {"diff": {"approved": False, "reviewed_head": base_head}}},
    )
    assert seed_last_reviewed_head(unapproved_ctx) is None
    assert "delta" not in unapproved_ctx.review_state

    critical_ctx = FlowContext(
        intent_data={"slug": "critical"},
        review_state={
            "delta": {"last_critical": True, "scoped_chain": True},
            "gates": {"diff": {"approved": True, "reviewed_head": base_head}},
        },
    )
    assert seed_last_reviewed_head(critical_ctx) == base_head
    assert critical_ctx.review_state["delta"]["last_critical"] is True
    assert critical_ctx.review_state["delta"]["scoped_chain"] == 0
