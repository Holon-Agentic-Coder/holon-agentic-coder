from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import (
    PR_TIMEOUT_SECONDS,
    GitHubAdapter,
    pr_set_draft_state,
)
from sandbox_executor.flow.github.pr_halt import (
    hold_halted_pr,
    hold_superseded_prs,
    is_flow_approved,
    on_hold_marker,
    superseded_marker,
)
from sandbox_executor.flow.github.pr_hold_clear import hold_cleared_marker
from sandbox_executor.flow.github.pr_lifecycle import open_pr_lifecycle
from sandbox_executor.flow.pipeline import PipelineEngine
from sandbox_executor.flow.stages.review import _review_loop_with_step_down

SECRET_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class RecordingRun:
    def __init__(self, *results: Any) -> None:
        self.results = list(results)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kwargs))
        result = self.results.pop(0) if self.results else (0, "", "")
        if isinstance(result, BaseException):
            raise result
        returncode, stdout, stderr = result
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def _adapter(run: RecordingRun, *, available: bool = True) -> GitHubAdapter:
    return GitHubAdapter(
        "/repo",
        {"HTTP_PROXY": "http://127.0.0.1:8080"},
        run=run,
        which=(lambda _: "/usr/bin/gh") if available else (lambda _: None),
    )


def _pr_view_json(
    number: int = 42,
    *,
    state: str = "OPEN",
    is_draft: bool = False,
    comments: list[dict[str, str]] | None = None,
) -> str:
    return json.dumps(
        {
            "number": number,
            "state": state,
            "isDraft": is_draft,
            "comments": comments if comments is not None else [],
        }
    )


def _context(
    *,
    execution_branch: str | None = "feat/halted",
    dry_run: bool = False,
    skip_push: bool = False,
    superseded: list[int] | None = None,
    stage_results: dict[str, StageResult] | None = None,
) -> FlowContext:
    return FlowContext(
        target_worktree="/repo",
        execution_branch=execution_branch,
        dry_run=dry_run,
        skip_push=skip_push,
        token_reduce=False,
        superseded_pull_requests=list(superseded or []),
        stage_results=dict(stage_results or {}),
    )


def test_adapter_lifecycle_helpers_pin_argvs_and_missing_gh() -> None:
    run = RecordingRun((0, _pr_view_json(77), ""), (0, "", ""), (0, "", ""), (0, "", ""), (0, "ok", ""))
    github = _adapter(run)

    assert open_pr_lifecycle(github, "77", print, "hold clear") == (json.loads(_pr_view_json(77)), None)
    assert pr_set_draft_state(github, "77", draft=True).ok is True
    assert pr_set_draft_state(github, "77", draft=False).ok is True
    assert pr_set_draft_state(github, "77", draft=True).ok is True
    assert github.gh_result(["pr", "comment", "77", "--body", "hold on"]).ok is True
    assert [argv for argv, _ in run.calls] == [
        ["gh", "pr", "view", "77", "--json", "number,state,isDraft,comments"],
        ["gh", "pr", "ready", "--undo", "77"],
        ["gh", "pr", "ready", "77"],
        ["gh", "pr", "ready", "--undo", "77"],
        ["gh", "pr", "comment", "77", "--body", "hold on"],
    ]
    assert run.calls[0][1]["timeout"] == PR_TIMEOUT_SECONDS

    missing_run = RecordingRun()
    missing = _adapter(missing_run, available=False)
    assert open_pr_lifecycle(missing, "77", print, "hold clear") == (
        None,
        {"target": "77", "ok": False, "skipped": True, "reason": "gh_unavailable"},
    )
    for res in (
        pr_set_draft_state(missing, "77", draft=True),
        pr_set_draft_state(missing, "77", draft=False),
        pr_set_draft_state(missing, "77", draft=True),
        missing.gh_result(["pr", "comment", "77", "--body", "hold on"]),
    ):
        assert (res.available, res.ok, res.returncode) == (False, False, 127)
    assert missing_run.calls == []


def test_the_lifecycle_view_failure_is_redacted_logged_and_recorded() -> None:
    logged: list[str] = []
    github = _adapter(RecordingRun((1, "", f"denied for {SECRET_TOKEN}")))

    data, failure = open_pr_lifecycle(github, "77", logged.append, "draft/on-hold transition")

    assert data is None and failure is not None
    assert failure["ok"] is False and failure["skipped"] is False
    assert SECRET_TOKEN not in failure["error"] and "denied" in failure["error"]
    assert logged == [f"WARNING: Failed to inspect PR 77 for draft/on-hold transition: {failure['error']}"]


@pytest.mark.parametrize(
    ("stage_results", "expected_cause_key", "expected_snippet"),
    [
        (
            {"execute": StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="unit tests failed")},
            "execute-failed",
            "unit tests failed",
        ),
        (
            {
                "review": StageResult(
                    stage=FlowStage.REVIEW,
                    status=StageStatus.FAILED,
                    error="consensus blocked",
                    payload={"pr": {"pr_number": 55}},
                )
            },
            "review-failed",
            "consensus blocked",
        ),
        (
            {
                "review": StageResult(
                    stage=FlowStage.REVIEW,
                    status=StageStatus.HALTED_FOR_HUMAN,
                    error="human review required",
                    payload={"pr": {"pr_number": 56}},
                )
            },
            "review-halted_for_human",
            "human review required",
        ),
        (
            {
                "review": StageResult(
                    stage=FlowStage.REVIEW,
                    status=StageStatus.APPROVED,
                    payload={"pr": {"pr_number": 57}},
                ),
                "calibrate": StageResult(
                    stage=FlowStage.CALIBRATE,
                    status=StageStatus.FAILED,
                    error="end-of-flow sync blocked",
                ),
            },
            "calibrate-failed",
            "end-of-flow sync blocked",
        ),
    ],
)
def test_hold_halted_pr_reverts_open_non_draft_and_posts_cause_comment(
    stage_results: dict[str, StageResult],
    expected_cause_key: str,
    expected_snippet: str,
) -> None:
    pr_num = (
        stage_results["review"].payload["pr"]["pr_number"]
        if "review" in stage_results and "pr" in stage_results["review"].payload
        else 42
    )
    run = RecordingRun((0, _pr_view_json(pr_num, is_draft=False), ""), (0, "", ""), (0, "", ""))
    ctx = _context(stage_results=stage_results)

    outcome = hold_halted_pr(ctx, github=_adapter(run))

    assert outcome["ok"] is True
    assert outcome["skipped"] is False
    assert outcome["marked_draft"] is True
    assert outcome["commented"] is True
    assert run.calls[1][0] == ["gh", "pr", "ready", "--undo", str(pr_num)]
    comment_argv = run.calls[2][0]
    assert comment_argv[:4] == ["gh", "pr", "comment", str(pr_num)]
    assert comment_argv[4] == "--body"
    assert expected_snippet in comment_argv[5]
    assert on_hold_marker(expected_cause_key) in comment_argv[5]


@pytest.mark.parametrize("calibrate_status", [StageStatus.SUCCESS, StageStatus.SKIPPED])
def test_hold_halted_pr_is_noop_when_flow_is_approved(calibrate_status: StageStatus) -> None:
    run = RecordingRun((0, _pr_view_json(9, is_draft=False, comments=[]), ""))
    ctx = _context(
        stage_results={
            "review": StageResult(
                stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload={"pr": {"pr_number": 9}}
            ),
            "calibrate": StageResult(stage=FlowStage.CALIBRATE, status=calibrate_status),
        }
    )

    assert is_flow_approved(ctx) is True
    outcome = hold_halted_pr(ctx, github=_adapter(run))
    assert outcome == {"target": "9", "ok": True, "skipped": True, "reason": "not_held"}
    assert [argv[:3] for argv, _ in run.calls] == [["gh", "pr", "view"]]


@pytest.mark.parametrize(
    ("kwargs", "expected_reason"),
    [
        ({"dry_run": True}, "dry_run"),
        ({"skip_push": True}, "skip_push"),
        ({"execution_branch": None}, "no_pr_target"),
        ({"execution_branch": "   "}, "no_pr_target"),
    ],
)
def test_hold_halted_pr_skips_guarded_contexts(kwargs: dict[str, Any], expected_reason: str) -> None:
    run = RecordingRun()
    ctx = _context(
        stage_results={"execute": StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="boom")},
        **kwargs,
    )

    outcome = hold_halted_pr(ctx, github=_adapter(run))
    assert outcome == {"ok": True, "skipped": True, "reason": expected_reason}
    assert run.calls == []


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_hold_halted_pr_skips_closed_or_merged_pr(state: str) -> None:
    run = RecordingRun((0, _pr_view_json(42, state=state, is_draft=False), ""))
    ctx = _context(
        stage_results={"execute": StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="boom")}
    )

    outcome = hold_halted_pr(ctx, github=_adapter(run))
    assert outcome == {"target": "feat/halted", "ok": True, "skipped": True, "reason": "not_open"}
    assert len(run.calls) == 1


def test_hold_halted_pr_idempotency_variants() -> None:
    marker = on_hold_marker("execute-failed")
    ctx = _context(
        stage_results={"execute": StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="boom")}
    )

    already_draft_run = RecordingRun((0, _pr_view_json(42, is_draft=True, comments=[]), ""), (0, "", ""))
    res1 = hold_halted_pr(ctx, github=_adapter(already_draft_run))
    assert (res1["already_draft"], res1["marked_draft"], res1["already_commented"], res1["commented"]) == (
        True,
        False,
        False,
        True,
    )
    assert [argv[:3] for argv, _ in already_draft_run.calls] == [["gh", "pr", "view"], ["gh", "pr", "comment"]]

    both_done_run = RecordingRun((0, _pr_view_json(42, is_draft=True, comments=[{"body": f"prior\n{marker}"}]), ""))
    res2 = hold_halted_pr(ctx, github=_adapter(both_done_run))
    assert (res2["already_draft"], res2["marked_draft"], res2["already_commented"], res2["commented"]) == (
        True,
        False,
        True,
        False,
    )
    assert len(both_done_run.calls) == 1

    comment_exists_run = RecordingRun(
        (0, _pr_view_json(42, is_draft=False, comments=[{"body": f"prior\n{marker}"}]), ""),
        (0, "", ""),
    )
    res3 = hold_halted_pr(ctx, github=_adapter(comment_exists_run))
    assert (res3["already_draft"], res3["marked_draft"], res3["already_commented"], res3["commented"]) == (
        False,
        True,
        True,
        False,
    )
    assert [argv[:3] for argv, _ in comment_exists_run.calls] == [["gh", "pr", "view"], ["gh", "pr", "ready"]]


def test_hold_halted_pr_fail_soft_errors_and_secret_redaction() -> None:
    ctx = _context(
        stage_results={
            "execute": StageResult(
                stage=FlowStage.EXECUTE,
                status=StageStatus.FAILED,
                error=f"leaked secret {SECRET_TOKEN}",
            )
        }
    )

    unavail = hold_halted_pr(ctx, github=_adapter(RecordingRun(), available=False))
    assert unavail == {"target": "feat/halted", "ok": False, "skipped": True, "reason": "gh_unavailable"}

    view_err = hold_halted_pr(ctx, github=_adapter(RecordingRun((1, "", f"view failed {SECRET_TOKEN}"))))
    assert view_err["ok"] is False and SECRET_TOKEN not in view_err["error"]

    bad_json = hold_halted_pr(ctx, github=_adapter(RecordingRun((0, "{not-json", ""))))
    assert bad_json["ok"] is False and bad_json["error"] == "invalid gh pr view JSON"

    os_err = hold_halted_pr(ctx, github=_adapter(RecordingRun(OSError(f"spawn failed {SECRET_TOKEN}"))))
    assert os_err["ok"] is False and SECRET_TOKEN not in os_err["error"]

    draft_fail_run = RecordingRun(
        (0, _pr_view_json(42, is_draft=False), ""),
        (1, "", f"ready undo failed {SECRET_TOKEN}"),
        (0, "", ""),
    )
    draft_fail = hold_halted_pr(ctx, github=_adapter(draft_fail_run))
    assert draft_fail["ok"] is False
    assert draft_fail["marked_draft"] is False
    assert draft_fail["commented"] is True
    assert SECRET_TOKEN not in str(draft_fail["draft_error"])
    assert SECRET_TOKEN not in draft_fail_run.calls[2][0][5]

    comment_fail_run = RecordingRun(
        (0, _pr_view_json(42, is_draft=False), ""),
        (0, "", ""),
        (1, "", f"comment failed {SECRET_TOKEN}"),
    )
    comment_fail = hold_halted_pr(ctx, github=_adapter(comment_fail_run))
    assert comment_fail["ok"] is False
    assert comment_fail["marked_draft"] is True
    assert comment_fail["commented"] is False
    assert SECRET_TOKEN not in str(comment_fail["comment_error"])
    assert all(SECRET_TOKEN not in line for line in ctx.logs)


@pytest.mark.parametrize("action", ["create", "edit"])
def test_hold_superseded_prs_reverts_and_comments_on_create_and_edit(action: str) -> None:
    run = RecordingRun(
        (0, _pr_view_json(101, is_draft=False), ""),
        (0, "", ""),
        (0, "", ""),
        (0, _pr_view_json(102, is_draft=False), ""),
        (0, "", ""),
        (0, "", ""),
    )
    ctx = _context(superseded=[101, 102])
    pr_res = {"success": True, "action": action, "pr_number": 200}

    outcomes = hold_superseded_prs(ctx, pr_res, github=_adapter(run))

    assert len(outcomes) == 2
    assert all(item["ok"] and item["marked_draft"] and item["commented"] for item in outcomes)
    assert run.calls[1][0] == ["gh", "pr", "ready", "--undo", "101"]
    assert "#200" in run.calls[2][0][5] and superseded_marker(200) in run.calls[2][0][5]
    assert run.calls[4][0] == ["gh", "pr", "ready", "--undo", "102"]
    assert "#200" in run.calls[5][0][5] and superseded_marker(200) in run.calls[5][0][5]


def test_hold_superseded_prs_dedup_self_exclusion_idempotency_and_fail_soft() -> None:
    marker = superseded_marker(200)
    run = RecordingRun(
        (0, _pr_view_json(101, is_draft=True, comments=[{"body": f"taken over\n{marker}"}]), ""),
        (1, "", "gh view boom"),
        (0, _pr_view_json(103, state="CLOSED", is_draft=False), ""),
        (0, _pr_view_json(104, is_draft=False), ""),
        (0, "", ""),
        (0, "", ""),
    )
    ctx = _context(superseded=[200, 0, -5, 101, 101, 102, 103, 104])
    pr_res = {"success": True, "action": "create", "pr_number": 200}

    outcomes = hold_superseded_prs(ctx, pr_res, github=_adapter(run))

    assert len(outcomes) == 4
    assert outcomes[0]["target"] == "101" and outcomes[0]["already_draft"] and outcomes[0]["already_commented"]
    assert outcomes[1]["target"] == "102" and outcomes[1]["ok"] is False
    assert outcomes[2] == {"target": "103", "ok": True, "skipped": True, "reason": "not_open"}
    assert outcomes[3]["target"] == "104" and outcomes[3]["marked_draft"] and outcomes[3]["commented"]


@pytest.mark.parametrize(
    ("ctx_kwargs", "pr_res"),
    [
        ({"dry_run": True, "superseded": [101]}, {"success": True, "pr_number": 200}),
        ({"skip_push": True, "superseded": [101]}, {"success": True, "pr_number": 200}),
        ({"superseded": []}, {"success": True, "pr_number": 200}),
        ({"superseded": [101]}, None),
        ({"superseded": [101]}, {"success": False, "pr_number": 200}),
        ({"superseded": [101]}, {"success": True, "pr_number": None}),
        ({"superseded": [200]}, {"success": True, "pr_number": 200}),
    ],
)
def test_hold_superseded_prs_skips_invalid_or_guarded_inputs(ctx_kwargs: dict[str, Any], pr_res: Any) -> None:
    run = RecordingRun()
    ctx = _context(**ctx_kwargs)
    assert hold_superseded_prs(ctx, pr_res, github=_adapter(run)) == []
    assert run.calls == []


def test_pipeline_engine_run_invokes_hold_halted_pr_on_halted_and_skips_on_approved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    halted_ctx = _context(dry_run=False)
    halted_engine = PipelineEngine(halted_ctx, from_stage=FlowStage.EXECUTE)
    failed_exec = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="stage 3 failed")
    halted_calls: list[FlowContext] = []
    with monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.flow.pipeline.pre_run_guard_error", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.pipeline._resume_context_error", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.pipeline.at_stage_boundary", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.pipeline.run_execute_stage", lambda *_a, **_kw: failed_exec)
        mp.setattr("sandbox_executor.flow.pipeline.save_checkpoint", lambda *_a, **_kw: "")
        mp.setattr("sandbox_executor.flow.pipeline.validate_stage_ledger", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.pipeline.restore_starting_branch", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.pipeline.hold_halted_pr", lambda ctx: halted_calls.append(ctx))
        halted_engine.run()
    assert halted_calls == [halted_ctx]

    approved_ctx = _context(dry_run=False)
    approved_ctx.skip_calibrate = True
    approved_engine = PipelineEngine(approved_ctx, from_stage=FlowStage.REVIEW)
    approved_review = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={"pr": {"pr_number": 88}},
    )
    end_sync = type("EndSync", (), {"blocked": False, "clean": True, "reason": ""})()
    approved_run = RecordingRun((0, _pr_view_json(88, is_draft=False, comments=[]), ""))
    approved_github = _adapter(approved_run)
    with monkeypatch.context() as mp:
        mp.setattr("sandbox_executor.flow.pipeline.pre_run_guard_error", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.pipeline._resume_context_error", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.pipeline.at_stage_boundary", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.pipeline.run_review_stage", lambda *_a, **_kw: approved_review)
        mp.setattr("sandbox_executor.flow.pipeline.finish_flow", lambda *_a, **_kw: end_sync)
        mp.setattr("sandbox_executor.flow.pipeline.save_checkpoint", lambda *_a, **_kw: "")
        mp.setattr("sandbox_executor.flow.pipeline.validate_stage_ledger", lambda *_a, **_kw: None)
        mp.setattr("sandbox_executor.flow.pipeline.restore_starting_branch", lambda *_a, **_kw: None)
        mp.setattr(
            "sandbox_executor.flow.github.pr_halt.GitHubAdapter",
            lambda *_args, **_kwargs: approved_github,
        )
        approved_engine.run()
    assert [argv for argv, _ in approved_run.calls] == [
        ["gh", "pr", "view", "88", "--json", "number,state,isDraft,comments"]
    ]


def test_review_loop_with_step_down_invokes_hold_superseded_prs(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _context(superseded=[101])
    fake_pr = {"success": True, "action": "create", "pr_number": 200}
    fake_loop_res = {"consensus": {"approved": True}, "pr": fake_pr, "reviewers": []}
    fake_github = _adapter(RecordingRun())
    superseded_calls: list[tuple[FlowContext, Any, Any]] = []

    monkeypatch.setattr("sandbox_executor.flow.stages.review.GitHubAdapter", lambda *_a, **_kw: fake_github)
    monkeypatch.setattr("sandbox_executor.flow.stages.review._run_engine_review_loop", lambda *_a, **_kw: fake_loop_res)
    monkeypatch.setattr(
        "sandbox_executor.flow.stages.review.hold_superseded_prs",
        lambda call_ctx, pr_res, *, github=None: superseded_calls.append((call_ctx, pr_res, github)),
    )
    loop_res, step_downs = _review_loop_with_step_down(ctx)

    assert loop_res is fake_loop_res
    assert step_downs == []
    assert superseded_calls == [(ctx, fake_pr, fake_github)]


def _approved_context(pr_number: int = 73) -> FlowContext:
    return _context(
        stage_results={
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.APPROVED,
                payload={"pr": {"pr_number": pr_number}},
            ),
            "calibrate": StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
        }
    )


def test_hold_halted_pr_clears_held_draft_pr_when_approved() -> None:
    comments = [{"body": f"held earlier\n{on_hold_marker('execute-failed')}"}]
    run = RecordingRun((0, _pr_view_json(73, is_draft=True, comments=comments), ""), (0, "", ""), (0, "", ""))
    ctx = _approved_context(73)

    outcome = hold_halted_pr(ctx, github=_adapter(run))

    assert outcome == {
        "target": "73",
        "ok": True,
        "skipped": False,
        "already_ready": False,
        "marked_ready": True,
        "already_commented": False,
        "commented": True,
        "ready_error": None,
        "comment_error": None,
    }
    assert run.calls[1][0] == ["gh", "pr", "ready", "73"]
    comment_argv = run.calls[2][0]
    assert comment_argv[:5] == ["gh", "pr", "comment", "73", "--body"]
    assert "**Hold Cleared — Ready for Merge**" in comment_argv[5]
    assert hold_cleared_marker(1) in comment_argv[5]


def test_hold_halted_pr_clears_stale_on_hold_comment_on_non_draft_pr() -> None:
    comments = [{"body": f"held earlier\n{on_hold_marker('review-failed')}"}]
    run = RecordingRun((0, _pr_view_json(74, is_draft=False, comments=comments), ""), (0, "", ""))
    ctx = _approved_context(74)

    outcome = hold_halted_pr(ctx, github=_adapter(run))

    assert outcome["ok"] is True
    assert outcome["skipped"] is False
    assert (outcome["already_ready"], outcome["marked_ready"]) == (True, False)
    assert (outcome["already_commented"], outcome["commented"]) == (False, True)
    assert [argv[:3] for argv, _ in run.calls] == [["gh", "pr", "view"], ["gh", "pr", "comment"]]
    assert hold_cleared_marker(1) in run.calls[1][0][5]


def test_hold_halted_pr_is_idempotent_across_repeated_hold_clear_cycles() -> None:
    ctx = _approved_context(75)
    after_first_clear = [
        {"body": f"hold 1\n{on_hold_marker('execute-failed')}"},
        {"body": f"cleared 1\n{hold_cleared_marker(1)}"},
    ]
    noop_run = RecordingRun((0, _pr_view_json(75, is_draft=False, comments=after_first_clear), ""))
    noop_outcome = hold_halted_pr(ctx, github=_adapter(noop_run))
    assert noop_outcome == {"target": "75", "ok": True, "skipped": True, "reason": "not_held"}
    assert len(noop_run.calls) == 1

    second_cycle_comments = [
        *after_first_clear,
        {"body": f"hold 2\n{on_hold_marker('review-failed')}"},
    ]
    clear_again_run = RecordingRun(
        (0, _pr_view_json(75, is_draft=True, comments=second_cycle_comments), ""),
        (0, "", ""),
        (0, "", ""),
    )
    clear_again = hold_halted_pr(ctx, github=_adapter(clear_again_run))
    assert clear_again["ok"] is True
    assert clear_again["marked_ready"] is True
    assert clear_again["commented"] is True
    assert clear_again_run.calls[1][0] == ["gh", "pr", "ready", "75"]
    assert hold_cleared_marker(2) in clear_again_run.calls[2][0][5]


def test_hold_halted_pr_skips_superseded_pr_when_approved() -> None:
    comments = [
        {"body": f"hold\n{on_hold_marker('execute-failed')}"},
        {"body": f"superseded\n{superseded_marker(200)}"},
    ]
    run = RecordingRun((0, _pr_view_json(76, is_draft=True, comments=comments), ""))
    ctx = _approved_context(76)

    outcome = hold_halted_pr(ctx, github=_adapter(run))

    assert outcome == {"target": "76", "ok": True, "skipped": True, "reason": "superseded"}
    assert len(run.calls) == 1


def test_hold_halted_pr_approved_fail_soft_errors_and_secret_redaction() -> None:
    ctx = _approved_context(77)

    unavail = hold_halted_pr(ctx, github=_adapter(RecordingRun(), available=False))
    assert unavail == {"target": "77", "ok": False, "skipped": True, "reason": "gh_unavailable"}

    view_err = hold_halted_pr(ctx, github=_adapter(RecordingRun((1, "", f"view boom {SECRET_TOKEN}"))))
    assert view_err["ok"] is False and SECRET_TOKEN not in view_err["error"]

    bad_json = hold_halted_pr(ctx, github=_adapter(RecordingRun((0, "{broken", ""))))
    assert bad_json["ok"] is False and bad_json["error"] == "invalid gh pr view JSON"

    os_err = hold_halted_pr(ctx, github=_adapter(RecordingRun(OSError(f"spawn boom {SECRET_TOKEN}"))))
    assert os_err["ok"] is False and SECRET_TOKEN not in os_err["error"]

    on_hold = [{"body": f"held\n{on_hold_marker('execute-failed')}"}]
    ready_fail_run = RecordingRun(
        (0, _pr_view_json(77, is_draft=True, comments=on_hold), ""),
        (1, "", f"ready boom {SECRET_TOKEN}"),
        (0, "", ""),
    )
    ready_fail = hold_halted_pr(ctx, github=_adapter(ready_fail_run))
    assert ready_fail["ok"] is False
    assert ready_fail["marked_ready"] is False
    assert ready_fail["commented"] is True
    assert SECRET_TOKEN not in str(ready_fail["ready_error"])

    comment_fail_run = RecordingRun(
        (0, _pr_view_json(77, is_draft=True, comments=on_hold), ""),
        (0, "", ""),
        (1, "", f"comment boom {SECRET_TOKEN}"),
    )
    comment_fail = hold_halted_pr(ctx, github=_adapter(comment_fail_run))
    assert comment_fail["ok"] is False
    assert comment_fail["marked_ready"] is True
    assert comment_fail["commented"] is False
    assert SECRET_TOKEN not in str(comment_fail["comment_error"])
    assert all(SECRET_TOKEN not in line for line in ctx.logs)


HAC_PR_URL = "https://github.com/Holon-Agentic-Coder/holon-agentic-coder/pull/77"


def _superseded_comment(pr_url: Any) -> str:
    run = RecordingRun((0, _pr_view_json(101, is_draft=True), ""), (0, "", ""))
    pr_res = {"success": True, "action": "create", "pr_number": 77, "pr_url": pr_url}
    outcomes = hold_superseded_prs(_context(superseded=[101]), pr_res, github=_adapter(run))
    assert outcomes[0]["ok"] and outcomes[0]["commented"]
    return run.calls[1][0][5]


@pytest.mark.parametrize(
    ("pr_url", "opening"),
    [
        (HAC_PR_URL, f"Superseded by hac#77: {HAC_PR_URL}"),
        (
            "https://github.com/Holon-Agentic-Coder/holon-coherence/pull/77",
            "Superseded by coh#77: https://github.com/Holon-Agentic-Coder/holon-coherence/pull/77",
        ),
        (
            "https://github.com/octo/widgets/pull/77",
            "Superseded by widgets#77: https://github.com/octo/widgets/pull/77",
        ),
        (None, "Superseded by #77"),
        ("", "Superseded by #77"),
        (77, "Superseded by #77"),
    ],
)
def test_superseded_comment_opens_with_the_replacement_link(pr_url: Any, opening: str) -> None:
    comment = _superseded_comment(pr_url)
    assert comment.splitlines()[0] == opening
    assert "This PR is superseded by replacement PR #77 and has been marked as draft." in comment
    assert comment.endswith(f"\n\n{superseded_marker(77)}")


def test_each_superseded_pr_gets_one_linked_comment_and_a_second_pass_posts_nothing() -> None:
    pr_res = {"success": True, "action": "edit", "pr_number": 77, "pr_url": HAC_PR_URL}
    first_run = RecordingRun(
        (0, _pr_view_json(101, is_draft=True), ""),
        (0, "", ""),
        (0, _pr_view_json(102, is_draft=True), ""),
        (0, "", ""),
    )
    hold_superseded_prs(_context(superseded=[102, 101]), pr_res, github=_adapter(first_run))
    comments = [argv[5] for argv, _ in first_run.calls if argv[:3] == ["gh", "pr", "comment"]]
    assert [argv[3] for argv, _ in first_run.calls if argv[:3] == ["gh", "pr", "comment"]] == ["101", "102"]
    assert all(comment.startswith(f"Superseded by hac#77: {HAC_PR_URL}") for comment in comments)

    second_run = RecordingRun(
        (0, _pr_view_json(101, is_draft=True, comments=[{"body": comments[0]}]), ""),
        (0, _pr_view_json(102, is_draft=True, comments=[{"body": comments[1]}]), ""),
    )
    outcomes = hold_superseded_prs(_context(superseded=[101, 102]), pr_res, github=_adapter(second_run))
    assert all(item["ok"] and item["already_commented"] and not item["commented"] for item in outcomes)
    assert all(argv[:3] == ["gh", "pr", "view"] for argv, _ in second_run.calls)


def test_superseded_comment_gh_failures_are_fail_soft() -> None:
    pr_res = {"success": True, "action": "create", "pr_number": 77, "pr_url": HAC_PR_URL}
    run = RecordingRun(
        (0, _pr_view_json(101, is_draft=False), ""),
        (1, "", "ready failed"),
        (1, "", "comment failed"),
    )
    ctx = _context(superseded=[101])
    outcomes = hold_superseded_prs(ctx, pr_res, github=_adapter(run))
    assert outcomes[0]["ok"] is False
    assert outcomes[0]["draft_error"] and outcomes[0]["comment_error"]

    raising = _context(superseded=[101])
    failures = hold_superseded_prs(raising, pr_res, github=_adapter(RecordingRun(OSError("gh crashed"))))
    assert failures[0]["ok"] is False
    assert any("WARNING" in line for line in raising.logs)


ACCEPTANCE_HEAD = "a" * 40
ACCEPTANCE_CRITERIA = ["The loop records the verdict", "A failed check halts the flow"]


def _acceptance_record(head_sha: str = ACCEPTANCE_HEAD, *unmet: str) -> dict[str, Any]:
    verdicts = [
        {"criterion": text, "verdict": "unmet" if text in unmet else "met", "reason": f"diff judged {text[:10]}"}
        for text in ACCEPTANCE_CRITERIA
    ]
    return {"head_sha": head_sha, "criteria": list(ACCEPTANCE_CRITERIA), "verdicts": verdicts}


def _approved_with_issue(consensus_extra: dict[str, Any], closing_issue: str | None = "#42") -> FlowContext:
    consensus = {"approved": True, "target_commit": ACCEPTANCE_HEAD, **consensus_extra}
    ctx = _context(
        stage_results={
            "review": StageResult(
                stage=FlowStage.REVIEW,
                status=StageStatus.APPROVED,
                payload={"pr": {"pr_number": 9}, "consensus": consensus},
            ),
            "calibrate": StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
        }
    )
    ctx.closing_issue = closing_issue
    return ctx


def _held_comment(ctx: FlowContext) -> tuple[dict[str, Any], str, list[list[str]]]:
    run = RecordingRun((0, _pr_view_json(9, is_draft=False, comments=[]), ""), (0, "", ""), (0, "", ""))
    outcome = hold_halted_pr(ctx, github=_adapter(run))
    comments = [argv[5] for argv, _ in run.calls if argv[:3] == ["gh", "pr", "comment"]]
    return outcome, comments[0] if comments else "", [argv for argv, _ in run.calls]


@pytest.mark.parametrize(
    "record",
    [
        _acceptance_record(),
        {**_acceptance_record("b" * 40), "covers_head_sha": ACCEPTANCE_HEAD},
        {"head_sha": ACCEPTANCE_HEAD, "criteria": [], "verdicts": []},
    ],
)
def test_an_approved_flow_with_a_covering_acceptance_record_leaves_draft(record: dict[str, Any]) -> None:
    ctx = _approved_with_issue({"acceptance_record": record})

    assert is_flow_approved(ctx) is True
    outcome, comment, calls = _held_comment(ctx)
    assert outcome["reason"] == "not_held"
    assert comment == ""
    assert ["gh", "pr", "ready", "--undo", "9"] not in calls


@pytest.mark.parametrize(
    "consensus_extra",
    [{}, {"acceptance_record": _acceptance_record("c" * 40)}, {"acceptance_record": {"head_sha": ACCEPTANCE_HEAD}}],
)
def test_an_approved_flow_without_a_covering_record_stays_draft(consensus_extra: dict[str, Any]) -> None:
    ctx = _approved_with_issue(consensus_extra)

    assert is_flow_approved(ctx) is False
    outcome, comment, calls = _held_comment(ctx)
    assert outcome["ok"] is True
    assert ["gh", "pr", "ready", "--undo", "9"] in calls
    assert f"No acceptance record covers head {ACCEPTANCE_HEAD}." in comment
    assert on_hold_marker("acceptance-unverified") in comment


def test_unmet_acceptance_criteria_keep_the_pr_draft_and_name_every_criterion() -> None:
    ctx = _approved_with_issue({"acceptance_record": _acceptance_record(ACCEPTANCE_HEAD, *ACCEPTANCE_CRITERIA)})

    assert is_flow_approved(ctx) is False
    _outcome, comment, _calls = _held_comment(ctx)
    assert "2 acceptance criteria unmet" in comment
    assert all(f"{text}: diff judged {text[:10]}" in comment for text in ACCEPTANCE_CRITERIA)
    assert on_hold_marker("acceptance-unmet") in comment


def test_a_failed_acceptance_check_keeps_the_pr_draft_and_names_the_cause() -> None:
    ctx = _approved_with_issue({"acceptance_failure": "the judge wrote no reply"})

    assert is_flow_approved(ctx) is False
    _outcome, comment, _calls = _held_comment(ctx)
    assert "Acceptance check failed: the judge wrote no reply" in comment
    assert on_hold_marker("acceptance-check-failed") in comment


@pytest.mark.parametrize("consensus_extra", [{}, {"status": "merged"}])
def test_a_flow_without_a_linked_issue_or_with_a_merged_pr_keeps_todays_ready_rule(
    consensus_extra: dict[str, Any],
) -> None:
    closing_issue = None if not consensus_extra else "#42"

    assert is_flow_approved(_approved_with_issue(consensus_extra, closing_issue)) is True
