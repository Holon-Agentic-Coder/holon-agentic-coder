from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from sandbox_executor.flow import run_review_loop
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.review_pr_open import open_review_pr, raised_pr_result
from sandbox_executor.review_target import DiffVerdict

from tests.flow.github.fake_github import FakeGitHub, ci_checks_payload
from tests.review_fakes import FakeEnsemble, install_fake_reviewers
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx

_CREATED = {"attempted": True, "success": True, "action": "create", "pr_number": 7, "output": "", "pr_url": "u"}
_FAILURE_LINE = "[Review Loop] WARNING: PR create failed for 'feat': HTTP 422: Validation Failed; "
_FAILURE_LINE += "review stops before any reviewer runs."


def _failed(output: str) -> dict[str, Any]:
    return {"attempted": True, "success": False, "action": "error", "pr_number": None, "output": output}


def _scripted(*results: dict[str, Any]) -> tuple[Callable[[], dict[str, Any]], list[dict[str, Any]]]:
    pending, attempts = list(results), []

    def attempt() -> dict[str, Any]:
        attempts.append(pending[0])
        return pending.pop(0) if len(pending) > 1 else pending[0]

    return attempt, attempts


def test_a_transient_failure_then_a_created_pr_retries_once():
    attempt, attempts = _scripted(_failed("connection reset by peer"), _CREATED)
    lines: list[str] = []
    sleeps: list[float] = []

    result, reason = open_review_pr(attempt, lines.append, "feat", sleep_fn=sleeps.append)

    assert (result["pr_number"], reason) == (7, None)
    assert len(sleeps) == 1 and len(attempts) == 2
    retry_lines = [line for line in lines if line.startswith("[Review Loop] PR create: transient")]
    assert len(retry_lines) == 1 and "on try 1 of 4" in retry_lines[0]
    assert lines.count("[Review Loop] PR create successful for 'feat'.") == 1


def test_a_success_needs_exactly_one_attempt():
    attempt, attempts = _scripted(_CREATED)
    sleeps: list[float] = []

    assert open_review_pr(attempt, lambda _line: None, "feat", sleep_fn=sleeps.append)[1] is None
    assert (len(attempts), sleeps) == (1, [])


def test_a_persistent_4xx_is_named_warned_and_not_retried(caplog):
    attempt, attempts = _scripted(_failed("HTTP 422: Validation Failed"))
    lines: list[str] = []
    sleeps: list[float] = []

    with caplog.at_level(logging.WARNING, logger="sandbox_executor.review_pr_open"):
        _result, reason = open_review_pr(attempt, lines.append, "feat", sleep_fn=sleeps.append)

    assert reason == "PR create failed for 'feat': HTTP 422: Validation Failed"
    assert (len(attempts), sleeps) == (1, [])
    warnings = [r for r in caplog.records if r.name == "sandbox_executor.review_pr_open"]
    assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING
    assert "HTTP 422: Validation Failed" in warnings[0].getMessage()
    assert _FAILURE_LINE in lines


def test_transient_failures_on_every_try_fail_with_the_last_error():
    errors = [_failed(f"connection reset by peer (try {n})") for n in range(1, 5)]
    attempt, attempts = _scripted(*errors)
    lines: list[str] = []
    sleeps: list[float] = []

    _result, reason = open_review_pr(attempt, lines.append, "feat", sleep_fn=sleeps.append)

    assert len(attempts) == len(sleeps) + 1
    assert reason is not None and reason.endswith("connection reset by peer (try 4)")
    assert any("no try left" in line for line in lines)


def test_an_empty_output_names_the_action():
    attempt, _attempts = _scripted(_failed(""))

    _result, reason = open_review_pr(attempt, lambda _line: None, "feat", sleep_fn=lambda _s: None)

    assert reason == "PR create failed for 'feat': gh reported no output (action error)"


def test_a_raised_exception_becomes_a_failed_result():
    result = raised_pr_result(RuntimeError("gh crashed"))

    assert (result["output"], result["success"], result["action"]) == ("RuntimeError: gh crashed", False, "error")


def test_a_raised_exception_has_its_secrets_redacted():
    token = "ghp_" + "A1b2C3d4E5f6G7h8"

    assert token not in raised_pr_result(RuntimeError(f"auth failed with {token}"))["output"]


@dataclass
class _ScriptedCreateGitHub(FakeGitHub):
    create_outcomes: list[str] = field(default_factory=list)

    def open_or_update(
        self, branch: str, base: str, title: str, body: str, *, draft: bool = False
    ) -> tuple[str, int | None, GhResult]:
        if self.create_outcomes:
            self.calls.append(("open_or_update", (branch, base, title, body)))
            return "create", None, GhResult(True, 1, "", self.create_outcomes.pop(0))
        return super().open_or_update(branch, base, title, body, draft=draft)


def _reviewable_github(**kwargs: Any) -> FakeGitHub:
    return FakeGitHub(
        views=[{"number": 7, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}] * 2,
        checks=ci_checks_payload(passed=1),
        head_sha="stage3-head",
        **kwargs,
    )


@pytest.fixture
def verified_diff(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    install_fake_reviewers(monkeypatch)
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_finalize._resolve_review_commit", lambda *_a, **_kw: "abc1234"
    )
    monkeypatch.setattr(
        "sandbox_executor.review_target.verify_review_diff", lambda *_a, **_kw: (DiffVerdict.VERIFIED, "1 path")
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_iteration.open_review_pr",
        functools.partial(open_review_pr, sleep_fn=sleeps.append),
    )
    return sleeps


def _assert_halted_before_review(res: dict[str, Any], logs: list[str], ensemble: FakeEnsemble) -> None:
    assert res["approved"] is False
    assert res["total_iterations"] == 0
    assert f"PR create failed for '{EXEC_TARGET}'" in str(res["error"])
    assert not any("Starting review iteration" in line for line in logs)
    assert ensemble.calls == []


def test_a_persistently_failing_create_stops_stage_4_and_a_resume_reviews(tmp_path, verified_diff):
    ctx = _ensemble_ctx(tmp_path)
    halted = FakeEnsemble()
    res = run_review_loop(
        ctx, max_iterations=1, auto_pr=True, run_ensemble_fn=halted, github=FakeGitHub(create_ok=False)
    )

    _assert_halted_before_review(res, ctx.logs, halted)
    resumed = FakeEnsemble()
    res = run_review_loop(ctx, max_iterations=1, auto_pr=True, run_ensemble_fn=resumed, github=_reviewable_github())

    assert sum("PR create successful" in line for line in ctx.logs) == 1
    assert len(resumed.calls) == 1
    assert res["total_iterations"] >= 1


def test_a_raising_create_stops_stage_4_with_a_warning(tmp_path, verified_diff, monkeypatch, caplog):
    def crash(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise RuntimeError("gh crashed")

    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration.create_or_update_pr", crash)
    ctx = _ensemble_ctx(tmp_path)
    ensemble = FakeEnsemble()
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.review_pr_open"):
        res = run_review_loop(
            ctx, max_iterations=1, auto_pr=True, run_ensemble_fn=ensemble, github=_reviewable_github()
        )

    _assert_halted_before_review(res, ctx.logs, ensemble)
    assert any("RuntimeError: gh crashed" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


def test_a_transient_create_failure_then_success_lets_review_proceed(tmp_path, verified_diff):
    ctx = _ensemble_ctx(tmp_path)
    ensemble = FakeEnsemble()
    github = _ScriptedCreateGitHub(
        views=[{"number": 7, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}] * 2,
        checks=ci_checks_payload(passed=1),
        head_sha="stage3-head",
        create_outcomes=["connection reset by peer"],
    )
    res = run_review_loop(ctx, max_iterations=1, auto_pr=True, run_ensemble_fn=ensemble, github=github)

    assert len(verified_diff) == 1
    assert github.methods().count("open_or_update") == 2
    assert sum("PR create successful" in line for line in ctx.logs) == 1
    assert len(ensemble.calls) == 1 and res["total_iterations"] == 1
