from __future__ import annotations

import argparse
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.budgets import StageTimer
from sandbox_executor.cli.commands import flow as flow_cmd
from sandbox_executor.cli.commands._flow_pr_state import pr_merge_or_queued_state
from sandbox_executor.cli.commands._flow_resume import apply_run_switches
from sandbox_executor.cli.commands._flow_resume_guard import (
    PrMergeStopped,
    PrMergeStopResult,
    PrWatchHooks,
    choose_resume_stage,
    seed_last_reviewed_head,
    watch_pr_while_running,
)
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.review.approval_coverage import SAME_FINGERPRINT, ApprovalCoverage
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.delta_review import decide_review_mode
from sandbox_executor.github_rate_limit_wait import GitHubRateLimitWait, rate_limit_wait_bound, scope_wait_bound_seconds

from tests.test_github_rate_limit_wait import WallClock, quota_headers


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _commit_file(repo: Path, name: str, content: str, msg: str, push: str | None = None) -> str:
    (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-m", msg)
    if push:
        _git(repo, "push", "-u", "origin", push)
    return _git(repo, "rev-parse", "HEAD")


def _init_feature_repo(tmp_path: Path) -> tuple[Path, str]:
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], capture_output=True, text=True, check=True)
    subprocess.run(["git", "clone", str(origin), str(repo)], capture_output=True, text=True, check=True)
    _commit_file(repo, "base.txt", "base\n", "initial", push="main")
    _git(repo, "checkout", "-b", "feature")
    return repo, _commit_file(repo, "feature.py", "VALUE = 1\n", "add feature", push="feature")


def _resume_args(**overrides: Any) -> argparse.Namespace:
    return argparse.Namespace(
        **{
            "checkpoint": "checkpoint.json",
            "from_stage": FlowStage.REVIEW.value,
            "dry_run": False,
            "skip_push": False,
            "skip_calibrate": False,
            "allow_overlap": False,
            "intent_file": None,
            "json": False,
            **overrides,
        }
    )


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
    _commit_file(repo, "unrelated.txt", "main advance\n", "advance main", push="main")

    _git(repo, "checkout", "feature")
    _git(repo, "merge", "--no-ff", "origin/main", "-m", "merge main")
    _git(repo, "push", "origin", "feature")
    merged_head = _git(repo, "rev-parse", "HEAD")
    assert merged_head != approved_head

    args = _resume_args()
    apply_run_switches(context, args)

    assert args.from_stage == FlowStage.CALIBRATE.value
    stderr = capsys.readouterr().err
    for token in (FlowStage.CALIBRATE.value, merged_head[:12], SAME_FINGERPRINT, fingerprint):
        assert token in stderr
    assert any(SAME_FINGERPRINT in line for line in context.logs)


def test_changed_fingerprint_keeps_review_stage(tmp_path: Path) -> None:
    repo, approved_head = _init_feature_repo(tmp_path)
    fingerprint = approval_fingerprint_of(str(repo), approved_head, "main")
    assert fingerprint is not None
    context = _approved_context(repo, approved_head, fingerprint)

    _commit_file(repo, "feature.py", "VALUE = 2\n", "change feature", push="feature")
    args = _resume_args()
    apply_run_switches(context, args)
    assert args.from_stage == FlowStage.REVIEW.value


def test_choose_resume_stage_fails_open_and_ignores_fresh_or_dry_run() -> None:
    context = FlowContext(intent_data={"slug": "x"}, execution_branch="feature")

    covered = ApprovalCoverage(True, SAME_FINGERPRINT, "pf2:abc")

    def _boom(*_args: Any) -> Any:
        raise RuntimeError("boom")

    for overrides in ({"checkpoint": None}, {"dry_run": True}):
        assert choose_resume_stage(
            _resume_args(**overrides), context, head_reader=lambda _r, _b: "abc1234", coverage_fn=lambda *_args: covered
        ) == (FlowStage.REVIEW.value, None)
    args = _resume_args()
    assert choose_resume_stage(args, context, head_reader=_boom, coverage_fn=lambda *_args: covered) == (
        FlowStage.REVIEW.value,
        None,
    )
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
def test_pr_merge_or_queued_state_parsing_and_fail_open(returncode: int, stdout: str, expected: str | None) -> None:
    assert (
        pr_merge_or_queued_state(
            ".", "feature", gh_runner=lambda *_a, **_kw: SimpleNamespace(returncode=returncode, stdout=stdout)
        )
        == expected
    )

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

    def _on_stop(res: PrMergeStopResult) -> None:
        events.append(f"on_stop:{res.state}")
        stopped_event.set()

    hooks = PrWatchHooks(
        state_reader=lambda _repo, _branch: next(polls, "merged"),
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


def test_watch_pr_mid_run_body_exception_waits_for_slow_reap_and_stops_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("sandbox_executor.cli.commands._flow_resume_guard._JOIN_TIMEOUT_SECONDS", 0.02)
    events: list[str] = []
    reap_started = threading.Event()
    release_reap = threading.Event()
    polls = iter([None, "merged"])

    def _reap() -> None:
        events.append("reap_start")
        reap_started.set()
        release_reap.wait(timeout=5.0)
        events.append("reap_done")

    hooks = PrWatchHooks(
        state_reader=lambda _repo, _branch: next(polls, "merged"),
        reap_fn=_reap,
        wait_fn=lambda: events.append("wait_done"),
        on_stop=lambda res: events.append(f"on_stop:{res.state}"),
    )
    timer = threading.Timer(0.1, release_reap.set)
    try:
        with (
            pytest.raises(PrMergeStopped) as exc_info,
            watch_pr_while_running(str(tmp_path), "feature-exc", poll_seconds=0.01, hooks=hooks),
        ):
            assert reap_started.wait(timeout=5.0)
            timer.start()
            raise RuntimeError("subprocess killed by mid-run reap")
    finally:
        release_reap.set()
        timer.cancel()

    assert exc_info.value.result == PrMergeStopResult(state="merged", branch="feature-exc", reaped=True)
    assert events == ["reap_start", "reap_done", "wait_done", "on_stop:merged"]
    assert not any(t.name == "holon-pr-watch-feature-exc" and t.is_alive() for t in threading.enumerate())


def test_watch_pr_body_exception_without_stop_propagates(tmp_path: Path) -> None:
    hooks = PrWatchHooks(state_reader=lambda _repo, _branch: None)
    with (
        pytest.raises(ValueError, match="real failure"),
        watch_pr_while_running(str(tmp_path), "feature-err", poll_seconds=0.05, hooks=hooks),
    ):
        raise ValueError("real failure")


def test_run_pipeline_and_report_returns_zero_on_pr_merge_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    context = FlowContext(intent_data={"slug": "guard"}, target_worktree=str(tmp_path), execution_branch="feature")
    calls: list[str] = []
    monkeypatch.setattr(flow_cmd.cli, "run_flow_pipeline", lambda **_kw: calls.append("pipeline") or {})
    monkeypatch.setattr(
        "sandbox_executor.cli.commands._flow_resume_guard.pr_merge_or_queued_state",
        lambda _repo, _branch, **_kw: "merged",
    )
    monkeypatch.setattr("sandbox_executor.cli.commands._flow_resume_guard.reap_flow_run", lambda: calls.append("reap"))

    assert flow_cmd._run_pipeline_and_report(_resume_args(), context) == 0
    assert calls == ["reap"]
    assert "merged" in capsys.readouterr().err


def test_seed_last_reviewed_head_recovers_from_diff_gate_for_delta_mode(tmp_path: Path) -> None:
    repo, base_head = _init_feature_repo(tmp_path)
    new_head = _commit_file(repo, "feature.py", "VALUE = 2\n", "small follow-up")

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
    assert context.review_state["delta"] == {
        "last_reviewed_head": base_head,
        "anchor_head": base_head,
        "scoped_chain": 0,
        "last_critical": False,
    }


def test_seed_last_reviewed_head_consensus_unapproved_and_last_critical_preserved(tmp_path: Path) -> None:
    repo, base_head = _init_feature_repo(tmp_path)
    new_head = _commit_file(repo, "feature.py", "VALUE = 3\n", "follow-up")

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


def test_watcher_inherits_the_wait_bound_and_returns_a_refusal_once_stopped(tmp_path: Path) -> None:
    clock = WallClock()
    stage_timer = StageTimer("plan", 7200.0, clock=clock.now)
    watcher_stop: list[threading.Event] = []
    published, read_done = threading.Event(), threading.Event()
    seen: list[tuple[float | None, int]] = []
    gh_calls: list[list[str]] = []

    def refusing_gh(argv: list[str], **_options: Any) -> Any:
        gh_calls.append(argv)
        watcher_stop[0].set()
        return quota_headers(0)

    def state_reader(_repo_dir: str, _branch: str) -> str | None:
        if threading.current_thread().name.startswith("holon-pr-watch-"):
            published.wait(timeout=5)
            result = GitHubRateLimitWait(refusing_gh, clock.rate_limit_clock)(["gh", "pr", "view"])
            seen.append((scope_wait_bound_seconds(), result.returncode))
            read_done.set()
        return None

    hooks = PrWatchHooks(state_reader=state_reader)
    with (
        rate_limit_wait_bound(lambda: 900.0, credit_timer=stage_timer),
        watch_pr_while_running(str(tmp_path), "feature-rl", poll_seconds=0.0, hooks=hooks) as stop_event,
    ):
        watcher_stop.append(stop_event)
        published.set()
        assert read_done.wait(timeout=5)

    assert seen == [(900.0, 1)]
    assert len(gh_calls) == 1
    assert clock.slept == []
    assert stage_timer.rate_limit_wait_seconds == 0.0


def test_choose_resume_stage_keeps_review_and_sends_calibrate_back_without_covering_record(tmp_path: Path) -> None:
    repo, approved_head = _init_feature_repo(tmp_path)
    fingerprint = approval_fingerprint_of(str(repo), approved_head, "main")
    context = _approved_context(repo, approved_head, fingerprint)
    context.intent_data["work_item"] = 42

    review_args = _resume_args(from_stage=FlowStage.REVIEW.value)
    stage, reason = choose_resume_stage(
        review_args,
        context,
        head_reader=lambda _r, _b: approved_head,
        acceptance_covered_fn=lambda _c, _r, _h: False,
    )
    assert stage == FlowStage.REVIEW.value and review_args.from_stage == FlowStage.REVIEW.value
    assert reason is not None and "no covering acceptance record" in reason

    calibrate_args = _resume_args(from_stage=FlowStage.CALIBRATE.value)
    stage, reason = choose_resume_stage(
        calibrate_args,
        context,
        head_reader=lambda _r, _b: approved_head,
        acceptance_covered_fn=lambda _c, _r, _h: False,
    )
    assert stage == FlowStage.REVIEW.value and calibrate_args.from_stage == FlowStage.REVIEW.value
    assert reason is not None and "no covering acceptance record" in reason

    covered_args = _resume_args(from_stage=FlowStage.CALIBRATE.value)
    stage, reason = choose_resume_stage(
        covered_args,
        context,
        head_reader=lambda _r, _b: approved_head,
        acceptance_covered_fn=lambda _c, _r, _h: True,
    )
    assert stage == FlowStage.CALIBRATE.value and reason is None
