from __future__ import annotations

import logging
from typing import Any

from sandbox_executor.flow.review.pr_closing_guard import refusal_message
from sandbox_executor.review_pr_open import failure_text, open_review_pr, raised_pr_result

from tests.review_fakes import FakeEnsemble, install_fake_reviewers
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs, _pr_opens


def _create_result(
    success: bool, output: str = "", action: str = "create", pr_number: int | None = None
) -> dict[str, Any]:
    return {
        "attempted": True,
        "success": success,
        "action": action,
        "pr_number": pr_number,
        "output": output,
        "pr_url": None,
    }


def test_transient_create_failure_retries_once_then_succeeds():
    outcomes = iter(
        [
            _create_result(False, "connection reset by peer", action="error"),
            _create_result(True, "https://github.com/o/r/pull/7", pr_number=7),
        ]
    )
    sleeps: list[float] = []
    logs: list[str] = []
    result, reason = open_review_pr(lambda: next(outcomes), logs.append, "feature/x", sleep_fn=sleeps.append)

    assert reason is None
    assert result["success"] is True
    assert result["pr_number"] == 7
    assert len(sleeps) == 1
    assert len(logs) == 2
    assert logs[0].startswith("[Review Loop] PR create: transient infrastructure failure on try 1 of")
    assert logs[1] == "[Review Loop] PR create successful for 'feature/x'."


def test_persistent_4xx_create_failure_is_not_retried_and_warns(caplog):
    caplog.set_level(logging.WARNING, logger="sandbox_executor.review_pr_open")
    failed = _create_result(False, "HTTP 422: Validation Failed", action="error")
    sleeps: list[float] = []
    logs: list[str] = []
    result, reason = open_review_pr(lambda: failed, logs.append, "feature/x", sleep_fn=sleeps.append)

    assert sleeps == []
    assert result["success"] is False
    assert reason == "PR create failed for 'feature/x': HTTP 422: Validation Failed"
    assert logs == [
        "[Review Loop] WARNING: PR create failed for 'feature/x': HTTP 422: Validation Failed; "
        "review stops before any reviewer runs."
    ]
    warnings = [
        record
        for record in caplog.records
        if record.name == "sandbox_executor.review_pr_open" and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "HTTP 422: Validation Failed" in warnings[0].getMessage()


def test_transient_failure_on_every_try_ends_with_the_last_error():
    calls = 0

    def attempt() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _create_result(False, "connection reset by peer", action="error")

    sleeps: list[float] = []
    logs: list[str] = []
    result, reason = open_review_pr(attempt, logs.append, "feature/x", sleep_fn=sleeps.append)

    assert calls == len(sleeps) + 1
    assert result["success"] is False
    assert reason == "PR create failed for 'feature/x': connection reset by peer"


def test_failure_text_names_the_action_when_gh_reports_no_output():
    assert failure_text(_create_result(False, "   ", action="update")) == "gh reported no output (action update)"
    logs: list[str] = []
    _, reason = open_review_pr(
        lambda: _create_result(False, "", action="error"), logs.append, "feature/x", sleep_fn=lambda _s: None
    )

    assert reason == "PR create failed for 'feature/x': gh reported no output (action error)"


def test_raised_pr_result_names_the_exception_and_redacts_agent_secrets():
    secret = "ghp_" + "a1b2c3d4e5f6g7h8i9j0"
    result = raised_pr_result(RuntimeError(f"gh crashed with {secret}"))

    assert secret not in result["output"]
    assert result["output"].startswith("RuntimeError: gh crashed with ")
    assert result["attempted"] is True
    assert result["success"] is False
    assert result["action"] == "error"
    assert result["pr_number"] is None
    assert result["pr_url"] is None


def test_failed_pr_create_halts_stage_four_before_any_reviewer(tmp_path, monkeypatch):
    from sandbox_executor.flow import run_review_loop

    ensemble = install_fake_reviewers(monkeypatch)
    stubs = _LoopStubs()
    stubs.github.open_error = "HTTP 422: Validation Failed"
    ctx = _ensemble_ctx(tmp_path)
    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2)

    assert res["consensus"]["approved"] is False
    assert res["total_iterations"] == 0
    assert res["error"] == f"PR create failed for '{EXEC_TARGET}': HTTP 422: Validation Failed"
    assert not any("Starting review iteration" in line for line in ctx.logs)
    assert ensemble.calls == []
    assert stubs.posts() == []


def test_raised_pr_create_halts_stage_four_with_the_exception_text(tmp_path, monkeypatch, caplog):
    from sandbox_executor.flow import run_review_loop

    caplog.set_level(logging.WARNING, logger="sandbox_executor.review_pr_open")
    install_fake_reviewers(monkeypatch)

    def raising_create(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("gh crashed")

    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration.create_or_update_pr", raising_create)
    stubs = _LoopStubs()
    ctx = _ensemble_ctx(tmp_path)
    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2)

    assert res["consensus"]["approved"] is False
    assert res["total_iterations"] == 0
    assert res["error"] == f"PR create failed for '{EXEC_TARGET}': RuntimeError: gh crashed"
    warnings = [
        record
        for record in caplog.records
        if record.name == "sandbox_executor.review_pr_open" and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "RuntimeError: gh crashed" in warnings[0].getMessage()
    assert not any("Starting review iteration" in line for line in ctx.logs)


def test_resume_of_stage_four_retries_the_create_and_runs_the_reviewer_once(tmp_path, monkeypatch):
    from sandbox_executor.flow import run_review_loop

    ensemble: FakeEnsemble = install_fake_reviewers(monkeypatch)
    failing = _LoopStubs()
    failing.github.open_error = "HTTP 422: Validation Failed"
    ctx = _ensemble_ctx(tmp_path)
    with failing:
        halted = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2)
    assert halted["consensus"]["approved"] is False

    working = _LoopStubs()
    with working:
        resumed = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2)

    assert resumed["consensus"]["approved"] is True
    assert resumed["total_iterations"] == 1
    assert _pr_opens(working.github)
    assert len(ensemble.calls) == 1


def test_body_closing_the_parent_work_item_is_refused_before_any_reviewer(tmp_path, monkeypatch):
    from sandbox_executor.flow import run_review_loop

    ensemble = install_fake_reviewers(monkeypatch)
    body = "## Summary\n\nChild slice.\n\n## Linked Issue\n\nCloses #1635\n"
    monkeypatch.setattr(
        "sandbox_executor.flow.review.ensemble._semantic_pr_text", lambda _context: ("feat(hac): child slice", body)
    )
    monkeypatch.setattr("sandbox_executor.flow.review.pr_closing_guard.repo_from_remote", lambda *_a: "octo/hac")
    creates: list[tuple] = []

    def recording_create(*args: Any, **kwargs: Any) -> dict[str, Any]:
        creates.append((args, kwargs))
        return _create_result(True, pr_number=9)

    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration.create_or_update_pr", recording_create)
    stubs = _LoopStubs()
    ctx = _ensemble_ctx(tmp_path)
    ctx.closing_issue = "octo/hac#1640"
    ctx.intent_data["work_item"] = 1635
    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2)

    assert res["consensus"]["approved"] is False
    assert res["total_iterations"] == 0
    assert res["error"] == f"PR create failed for '{EXEC_TARGET}': " + refusal_message(
        "octo/hac#1640", ["octo/hac#1635"]
    )
    assert "octo/hac#1640" in res["error"]
    assert "octo/hac#1635" in res["error"]
    assert creates == []
    assert _pr_opens(stubs.github) == []
    assert ensemble.calls == []
    assert not any("Starting review iteration" in line for line in ctx.logs)
    assert not any("transient infrastructure failure" in line for line in ctx.logs)
