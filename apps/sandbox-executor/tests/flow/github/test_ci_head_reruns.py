from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping

import pytest
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.flow.github.ci_head_checks import HeadCheck
from sandbox_executor.flow.github.ci_head_reruns import CancelledReruns


def _check(
    check_run_id: int,
    *,
    name: str = "ci",
    status: str = "completed",
    conclusion: str = "cancelled",
    run_id: str | None = "100",
) -> HeadCheck:
    return {
        "check_run_id": check_run_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "run_id": run_id,
    }


class _StubForge:
    def __init__(self, result: GhResult | None = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.branches: list[str] = []

    @property
    def proxy_env(self) -> Mapping[str, str] | None:
        return None

    @property
    def available(self) -> bool:
        return True

    def pr_view_number(self, branch: str) -> GhResult:
        raise NotImplementedError(branch)

    def open_or_update(self, branch: str, base: str, title: str, body: str) -> tuple[str, int | None, GhResult]:
        raise NotImplementedError(f"{branch}:{base}:{title}:{body}")

    def ci_checks(self, target: str, timeout: float) -> GhResult:
        raise NotImplementedError(f"{target}:{timeout}")

    def mergeability(self, branch: str) -> GhResult:
        self.branches.append(branch)
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result

    def post_review(self, target: str, flag: str, body: str) -> GhResult:
        raise NotImplementedError(f"{target}:{flag}:{body}")

    def post_comment(self, target: str, body: str) -> GhResult:
        raise NotImplementedError(f"{target}:{body}")

    def rerun_failed(self, run_id: str, timeout: float = 0.0) -> bool:
        raise NotImplementedError(f"{run_id}:{timeout}")

    def rerun_run(self, run_id: str, timeout: float = 0.0) -> bool:
        raise NotImplementedError(f"{run_id}:{timeout}")

    def gh(self, args: list[str], cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        raise NotImplementedError(f"{args}:{cwd}")

    def pr_head_sha(self, target: str, timeout: float = 0.0) -> str | None:
        raise NotImplementedError(f"{target}:{timeout}")


def test_retrigger_omitting_is_pr_merged_dispatches_and_tracks_state() -> None:
    dispatched: list[str] = []
    logs: list[str] = []
    reruns = CancelledReruns(lambda run_id: dispatched.append(run_id) or True, logs.append)

    checks = [_check(11, run_id="501"), _check(12, run_id="501")]
    assert reruns.retrigger(checks) is None
    assert dispatched == ["501"]
    assert reruns.run_ids == ["501"]
    assert reruns.seen_check_runs == {11, 12}
    assert logs == ["Merged-head CI: re-triggering cancelled run 501."]

    assert reruns.retrigger(checks) is None
    assert dispatched == ["501"]


def test_retrigger_fails_closed_when_run_id_missing() -> None:
    dispatched: list[str] = []
    reruns = CancelledReruns(lambda run_id: dispatched.append(run_id) or True, lambda _msg: None)

    error = reruns.retrigger([_check(21, name="unit-tests", run_id=None)])
    assert error == "cancelled check unit-tests has no Actions run to re-trigger"
    assert dispatched == []


def test_retrigger_fails_closed_when_cancelled_twice() -> None:
    dispatched: list[str] = []
    reruns = CancelledReruns(lambda run_id: dispatched.append(run_id) or True, lambda _msg: None)

    assert reruns.retrigger([_check(31, run_id="701")]) is None
    error = reruns.retrigger([_check(32, run_id="701")])
    assert error == "run 701 was cancelled again after its re-trigger (cancelled twice)"
    assert dispatched == ["701"]


def test_retrigger_fails_closed_when_dispatch_returns_false() -> None:
    logs: list[str] = []
    reruns = CancelledReruns(lambda _run_id: False, logs.append)

    error = reruns.retrigger([_check(41, run_id="801")])
    assert error == "re-triggering cancelled run 801 failed"
    assert reruns.run_ids == []
    assert reruns.seen_check_runs == {41}


def test_retrigger_skips_when_pr_is_merged() -> None:
    dispatched: list[str] = []
    logs: list[str] = []
    reruns = CancelledReruns(
        lambda run_id: dispatched.append(run_id) or True,
        logs.append,
        is_pr_merged=lambda: True,
    )

    assert reruns.retrigger([_check(51, run_id="901")]) is None
    assert dispatched == []
    assert reruns.run_ids == []
    assert reruns.seen_check_runs == set()
    assert logs == ["Merged-head CI: skipping re-trigger of cancelled runs; PR is already merged."]


def test_retrigger_merged_pr_short_circuits_before_unrunnable_or_repeat_errors() -> None:
    dispatched: list[str] = []
    logs: list[str] = []
    reruns = CancelledReruns(
        lambda run_id: dispatched.append(run_id) or True,
        logs.append,
        run_ids=["902"],
        is_pr_merged=lambda: True,
    )

    assert reruns.retrigger([_check(61, run_id=None)]) is None
    assert reruns.retrigger([_check(62, run_id="902")]) is None
    assert dispatched == []
    assert reruns.run_ids == ["902"]
    assert reruns.seen_check_runs == set()
    assert len(logs) == 2


def test_retrigger_dispatches_normally_when_pr_not_merged() -> None:
    dispatched: list[str] = []
    logs: list[str] = []
    reruns = CancelledReruns(
        lambda run_id: dispatched.append(run_id) or True,
        logs.append,
        is_pr_merged=lambda: False,
    )

    assert reruns.retrigger([_check(71, run_id="951")]) is None
    assert dispatched == ["951"]
    assert reruns.run_ids == ["951"]
    assert reruns.seen_check_runs == {71}
    assert logs == ["Merged-head CI: re-triggering cancelled run 951."]


def test_retrigger_does_not_call_is_pr_merged_without_unseen_cancelled_checks() -> None:
    calls = 0

    def check_merged() -> bool:
        nonlocal calls
        calls += 1
        return True

    reruns = CancelledReruns(
        lambda _run_id: True,
        lambda _msg: None,
        seen_check_runs={81},
        is_pr_merged=check_merged,
    )

    checks = [
        _check(81, run_id="961"),
        _check(82, status="completed", conclusion="success", run_id="962"),
        _check(83, status="in_progress", conclusion="", run_id="963"),
    ]
    assert reruns.retrigger(checks) is None
    assert calls == 0


@pytest.mark.parametrize("state", ["MERGED", "merged"])
def test_pr_merged_check_returns_true_for_merged_state(state: str) -> None:
    forge = _StubForge(GhResult(True, 0, json.dumps({"state": state}), ""))
    check = CancelledReruns.pr_merged_check("feature/branch", "/repo", github=forge)

    assert check() is True
    assert forge.branches == ["feature/branch"]


@pytest.mark.parametrize(
    "result",
    [
        GhResult(True, 0, json.dumps({"state": "OPEN"}), ""),
        GhResult(True, 0, json.dumps({"state": "CLOSED"}), ""),
        GhResult(True, 1, json.dumps({"state": "MERGED"}), "error"),
        GhResult(False, 127, "", "gh not found", error="gh not found"),
        GhResult(True, 0, "", ""),
        GhResult(True, 0, "not-json", ""),
        GhResult(True, 0, json.dumps(["MERGED"]), ""),
    ],
)
def test_pr_merged_check_returns_false_for_non_merged_or_invalid_results(result: GhResult) -> None:
    forge = _StubForge(result)
    check = CancelledReruns.pr_merged_check("feature/branch", "/repo", github=forge)

    assert check() is False


@pytest.mark.parametrize("error", [OSError("boom"), ValueError("bad")])
def test_pr_merged_check_returns_false_on_forge_errors(error: Exception) -> None:
    forge = _StubForge(error=error)
    check = CancelledReruns.pr_merged_check("feature/branch", "/repo", github=forge)

    assert check() is False


def test_retrigger_ignores_in_progress_sibling_finishing_cancellation() -> None:
    dispatched: list[str] = []
    reruns = CancelledReruns(lambda run_id: dispatched.append(run_id) or True, lambda _msg: None)

    initial = [
        _check(101, name="macos", status="completed", conclusion="cancelled", run_id="1001"),
        _check(102, name="linux", status="in_progress", conclusion="", run_id="1001"),
    ]
    assert reruns.retrigger(initial) is None
    assert dispatched == ["1001"]
    assert reruns.awaiting_rerun_start is True
    assert reruns.seen_check_runs == {101, 102}

    sibling_cancelled = [
        _check(101, name="macos", status="completed", conclusion="cancelled", run_id="1001"),
        _check(102, name="linux", status="completed", conclusion="cancelled", run_id="1001"),
    ]
    assert reruns.retrigger(sibling_cancelled) is None
    assert dispatched == ["1001"]
    assert reruns.awaiting_rerun_start is True


def test_retrigger_absorbs_delayed_sibling_cancellation_while_awaiting_rerun_start() -> None:
    dispatched: list[str] = []
    reruns = CancelledReruns(lambda run_id: dispatched.append(run_id) or True, lambda _msg: None)

    assert reruns.retrigger([_check(201, name="macos", run_id="1002")]) is None
    assert dispatched == ["1002"]
    assert reruns.awaiting_rerun_start is True

    delayed_sibling = [
        _check(201, name="macos", run_id="1002"),
        _check(202, name="windows", run_id="1002"),
    ]
    assert reruns.retrigger(delayed_sibling) is None
    assert dispatched == ["1002"]
    assert reruns.seen_check_runs == {201, 202}
    assert reruns.awaiting_rerun_start is True


def test_retrigger_clears_awaiting_start_on_new_check_and_fails_closed_on_subsequent_cancel() -> None:
    dispatched: list[str] = []
    reruns = CancelledReruns(lambda run_id: dispatched.append(run_id) or True, lambda _msg: None)

    assert reruns.retrigger([_check(301, name="macos", run_id="1003")]) is None
    assert reruns.awaiting_rerun_start is True

    started = [_check(302, name="macos", status="queued", conclusion="", run_id="1003")]
    assert reruns.retrigger(started) is None
    assert reruns.awaiting_rerun_start is False

    second_cancel = [_check(303, name="linux", status="completed", conclusion="cancelled", run_id="1003")]
    error = reruns.retrigger(second_cancel)
    assert error == "run 1003 was cancelled again after its re-trigger (cancelled twice)"
    assert dispatched == ["1003"]


def test_retrigger_fails_closed_on_new_cancelled_check_for_previously_in_progress_sibling() -> None:
    dispatched: list[str] = []
    reruns = CancelledReruns(lambda run_id: dispatched.append(run_id) or True, lambda _msg: None)

    initial = [
        _check(401, name="macos", status="completed", conclusion="cancelled", run_id="1004"),
        _check(402, name="linux", status="in_progress", conclusion="", run_id="1004"),
    ]
    assert reruns.retrigger(initial) is None
    assert dispatched == ["1004"]
    assert reruns.awaiting_rerun_start is True

    fast_cancelled_rerun = [
        _check(401, name="macos", status="completed", conclusion="cancelled", run_id="1004"),
        _check(402, name="linux", status="completed", conclusion="cancelled", run_id="1004"),
        _check(403, name="linux", status="completed", conclusion="cancelled", run_id="1004"),
    ]
    error = reruns.retrigger(fast_cancelled_rerun)
    assert error == "run 1004 was cancelled again after its re-trigger (cancelled twice)"
    assert dispatched == ["1004"]
