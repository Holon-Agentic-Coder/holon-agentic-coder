from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.base_ci_gate import (
    BASE_CI_PENDING_ENV,
    BASE_CI_POLL_SECONDS,
    BASE_CI_WAIT_SECONDS,
    BaseCiVerdict,
    check_base_ci,
)
from sandbox_executor.base_ci_settle import MERGE_QUEUE_GREEN, QUEUED_ONLY, settled_verdict
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github import ci_head_checks

from tests.test_base_ci_gate import HEAD, PLAN_BRANCH, STARTING_HEAD, FakeBase

MERGE_QUEUE_GREEN_ENDING = "merge_queue_green; its merge-queue checks all passed; push re-run still pending; proceeding"
QUEUED_ONLY_ENDING = "queued_only; only checks still waiting for a runner remain; proceeding"


def _check(
    name: str,
    status: str = "completed",
    conclusion: str = "success",
    event: str | None = None,
    suite_status: str | None = None,
) -> dict[str, Any]:
    check = {"name": name, "status": status, "conclusion": conclusion, "suite_status": suite_status or status}
    return check if event is None else {**check, "event": event}


def _queue_green(name: str) -> dict[str, Any]:
    return _check(name, event="merge_group")


def _push_running(name: str = "build (macos-latest)") -> dict[str, Any]:
    return _check(name, "in_progress", "", "push")


def _queued(name: str) -> dict[str, Any]:
    return _check(name, "queued", "")


MERGE_QUEUE_GREEN_CHECKS = [_queue_green("build"), _queue_green("unit"), _push_running()]


@pytest.fixture(autouse=True)
def _clear_pending_budget_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(BASE_CI_PENDING_ENV, raising=False)


def _context(tmp_path: Path, dry_run: bool = False) -> FlowContext:
    return FlowContext(target_worktree=str(tmp_path), intent_data={}, dry_run=dry_run, token_reduce=False)


def _gate(tmp_path: Path, base: FakeBase, dry_run: bool = False) -> tuple[BaseCiVerdict, list[str]]:
    context = _context(tmp_path, dry_run)
    return check_base_ci(context, ci_head_checks, base.seams()), context.logs


def test_green_merge_queue_beside_a_running_push_leg_proceeds_at_once(tmp_path: Path) -> None:
    base = FakeBase([MERGE_QUEUE_GREEN_CHECKS])

    verdict, logs = _gate(tmp_path, base)

    assert (verdict.verdict, verdict.proceed) == (MERGE_QUEUE_GREEN, True)
    assert base.sleeps == []
    assert logs[-1].endswith(MERGE_QUEUE_GREEN_ENDING)
    assert verdict.as_record()["pending_checks"] == ["build (macos-latest)"]


def test_only_runnerless_legs_left_proceed_at_once(tmp_path: Path) -> None:
    base = FakeBase([[_check("hygiene"), _queued("build (macos-latest)"), _queued("unit (macos-latest)")]])

    verdict, logs = _gate(tmp_path, base)

    assert (verdict.verdict, verdict.proceed) == (QUEUED_ONLY, True)
    assert base.sleeps == []
    assert logs[-1].endswith(QUEUED_ONLY_ENDING)


def test_running_leg_beside_queued_ones_keeps_polling_until_green(tmp_path: Path) -> None:
    running = [_check("hygiene"), _check("unit", "in_progress", ""), _queued("macos")]
    base = FakeBase([running, running, [_check("hygiene"), _check("unit"), _check("macos")]])

    verdict, logs = _gate(tmp_path, base)

    assert (verdict.verdict, verdict.proceed) == ("green", True)
    assert base.sleeps == [BASE_CI_POLL_SECONDS] * 2
    assert logs[-1].endswith("green; proceeding")


def test_failed_push_leg_beside_a_green_merge_queue_still_refuses(tmp_path: Path) -> None:
    checks = [_queue_green("build"), _queue_green("unit"), _check("unit (macos-latest)", conclusion="failure")]
    base = FakeBase([checks])

    verdict, logs = _gate(tmp_path, base)

    assert (verdict.verdict, verdict.proceed) == ("failed", False)
    assert base.sleeps == []
    assert logs[-1].endswith("; refusing")


def test_merge_queue_still_running_keeps_the_base_pending_until_the_budget_ends(tmp_path: Path) -> None:
    base = FakeBase([[_check("build", "in_progress", "", "merge_group"), _push_running()]])

    verdict, logs = _gate(tmp_path, base)

    assert (verdict.verdict, verdict.proceed) == ("pending", False)
    assert sum(base.sleeps) == BASE_CI_WAIT_SECONDS
    assert logs[-1].endswith("; refusing")


def test_cancelled_merge_queue_leg_still_refuses_as_cancelled(tmp_path: Path) -> None:
    checks = [_queue_green("build"), _check("unit", conclusion="cancelled", event="merge_group"), _push_running()]
    base = FakeBase([checks])

    verdict, logs = _gate(tmp_path, base)

    assert (verdict.verdict, verdict.proceed) == ("cancelled", False)
    assert base.sleeps == []
    assert logs[-1].endswith("; refusing")


def test_planned_flow_accepts_a_merge_queue_green_starting_base(tmp_path: Path) -> None:
    head_running = [_check("hygiene"), _push_running()]
    base = FakeBase(
        [head_running],
        starting_sha=STARTING_HEAD,
        answers_by_sha={HEAD: [head_running], STARTING_HEAD: [MERGE_QUEUE_GREEN_CHECKS]},
    )
    context = _context(tmp_path)
    context.plan_branch = PLAN_BRANCH

    verdict = check_base_ci(context, ci_head_checks, base.seams())

    assert (verdict.verdict, verdict.proceed, verdict.starting_base_sha) == ("pending", True, STARTING_HEAD)
    assert sum(base.sleeps) == BASE_CI_WAIT_SECONDS


def test_dry_run_logs_the_settled_line_and_never_sleeps(tmp_path: Path) -> None:
    base = FakeBase([MERGE_QUEUE_GREEN_CHECKS])

    verdict, logs = _gate(tmp_path, base, dry_run=True)

    assert (verdict.verdict, verdict.proceed) == (MERGE_QUEUE_GREEN, True)
    assert base.sleeps == []
    assert logs[-1].endswith(MERGE_QUEUE_GREEN_ENDING)


@pytest.mark.parametrize(
    ("checks", "expected"),
    [
        ([_check("hygiene"), _check("unit", "in_progress", "")], None),
        ([_check("build", event="merge_group", suite_status="in_progress"), _push_running()], None),
        ([_check("hygiene"), _check("unit", "waiting", "")], None),
        ([_check("hygiene"), _check("unit", "requested", "")], None),
        ([_queue_green("build"), _push_running()], MERGE_QUEUE_GREEN),
        ([_check("hygiene"), _queued("unit"), _queued("macos")], QUEUED_ONLY),
    ],
    ids=[
        "no-merge-queue-running-leg",
        "merge-queue-suite-pending",
        "waiting-leg",
        "requested-leg",
        "merge-queue-green",
        "queued-only",
    ],
)
def test_settled_verdict_rules(checks: list[dict[str, Any]], expected: str | None) -> None:
    assert settled_verdict(checks, ci_head_checks.classify_head_checks, ci_head_checks.is_pending) == expected
