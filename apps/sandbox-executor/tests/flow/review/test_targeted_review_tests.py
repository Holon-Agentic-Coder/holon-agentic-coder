from __future__ import annotations

import dataclasses
import functools
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import review_loop_verify
from sandbox_executor.entrypoint.targeted_test_mode import NO_TARGETED_TESTS_REASON, NOT_MEASURED, ReviewTestRun
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowStage, StageResult, StageStatus, conflict_resolver_role, target_sync_hooks
from sandbox_executor.flow.conflict_resolver_attempt import MergeSnapshot
from sandbox_executor.flow.conflict_resolver_role import _ConflictCodeResolver, _Try
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import (
    consolidated_verification,
    local_tests,
    loop_runtime,
    streaming_dispatch,
    sync_points,
    targeted_local_tests,
)
from sandbox_executor.flow.review.ci_evidence import apply_local_test_evidence
from sandbox_executor.flow.review.consolidated_verification import (
    _ConsolidatedTreeVerdict,
    _verify_consolidated_tree,
    _verify_targeted_tree,
)
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverInput, _dispatch_review_resolver
from sandbox_executor.flow.review.streaming_dispatch import _StreamingConfig, _StreamingCoordinator
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.flow.target_sync_result import SyncBoundary, SyncResult
from sandbox_executor.resolver_result import RESOLVER_RESULT_MARKER
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.review.test_consolidated_tree_verification import _ci_inputs

HEAD = "review-head"
CHANGED = frozenset({"src/pkg/b.py", "src/pkg/a.py"})
SORTED_CHANGED = ["src/pkg/a.py", "src/pkg/b.py"]
LINT, FULL_SUITE = ("uv", "run", "task", "lint"), ("uv", "run", "task", "test")
NOT_MEASURED_LOG = (
    "[Review Loop] Consolidated tree: no targeted tests selected, so tests were not measured; "
    "merge-request CI runs every test."
)


_finding = functools.partial(
    FindingRow, "R1-F1", "important", line=1, reviewers=(1,), summary="Fix edge case", recommendation="Update"
)
_gate = functools.partial(local_tests._ReviewTestGate, pr_head=lambda _target: None)


class _Recorder:
    def __init__(self, result: Any = None) -> None:
        self.result = result
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return self.result


def _measured(rate: float | None, exit_code: int = 0, error: str | None = None, **run: Any) -> TestMeasurement:
    passed = None if rate is None else int(rate * 10)
    failed = None if rate is None else 10 - passed
    return TestMeasurement(rate, passed, failed, None if rate is None else 0, exit_code, error, "tail", **run)


def _local_probe() -> dict[str, Any]:
    return {"source": "local_tests", "total": 1, "passed": 1, "failed": 0, "pending": 0, "all_passed": True}


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    found = SimpleNamespace(measure=_Recorder(), reader=_Recorder(CHANGED), failure_loop=_Recorder(), lint=[])

    def lint_runner(args: Any, cwd: str, env: Any) -> subprocess.CompletedProcess[str]:
        found.lint.append((tuple(args), cwd))
        return subprocess.CompletedProcess(list(args), found.lint_exit, stdout="lint output", stderr="")

    found.lint_exit = 0
    request = functools.partial(targeted_local_tests._review_test_request, changed_paths_since=found.reader)
    monkeypatch.setattr(local_tests, "run_measurement", found.measure)
    monkeypatch.setattr(local_tests, "_targeted_request", request)
    monkeypatch.setattr(local_tests, "_review_failure_loop", found.failure_loop)
    monkeypatch.setattr(local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=f"{HEAD}\n"))
    monkeypatch.setattr(consolidated_verification, "_runner", lint_runner)
    monkeypatch.setattr(consolidated_verification, "full_suite_slot", _Recorder())
    return found


def _context(tmp_path: Path, *, targeted: bool, **fields: Any) -> FlowContext:
    return FlowContext(
        repo_dir=str(tmp_path),
        execution_branch="I-1-x/P-2-a-b/E-3-a-b/_",
        targeted_review_tests=targeted,
        **{"intent_data": {"target_branch": "release"}, **fields},
    )


def test_flag_off_gate_measures_with_the_single_argument_call_and_records_full_mode(tmp_path, seams):
    seams.measure.result = _measured(1.0, seconds=12.3456)
    probe = _local_probe()

    assert _gate(_context(tmp_path, targeted=False), str(tmp_path)).evidence(probe) == (1.0, False)

    assert seams.measure.calls == [((str(tmp_path),), {})]
    assert seams.reader.calls == []
    assert (probe["test_mode"], probe["test_seconds"]) == ("full", 12.346)


@pytest.mark.parametrize(("intent_data", "target_ref"), [({"target_branch": "release"}, "release"), ({}, "main")])
def test_flag_on_gate_measures_only_the_tests_of_the_changed_paths(tmp_path, seams, intent_data, target_ref):
    seams.measure.result = _measured(1.0, mode="targeted", seconds=0.75)
    probe = _local_probe()

    rate, failed = _gate(_context(tmp_path, targeted=True, intent_data=intent_data), str(tmp_path)).evidence(probe)

    assert (rate, failed) == (1.0, False)
    assert seams.reader.calls == [((str(tmp_path), target_ref), {})]
    assert seams.measure.calls == [((str(tmp_path),), {"targeted": (SORTED_CHANGED, [])})]
    assert (probe["test_source"], probe["test_mode"], probe["test_seconds"]) == ("review_local", "targeted", 0.75)


def test_flag_on_gate_with_no_selected_test_is_not_measured_and_never_a_pass(tmp_path, seams):
    seams.measure.result = NOT_MEASURED
    gate, probe = _gate(_context(tmp_path, targeted=True), str(tmp_path)), _local_probe()

    rate, failed = gate.evidence(probe)
    blocked = apply_local_test_evidence(probe, failed, rate, False, True)
    gate.evidence(_local_probe())

    assert (rate, failed, blocked) == (None, False, True)
    assert (probe["measured"], probe["all_passed"]) == (False, False)
    assert probe["checks"] == [{"name": "local_tests", "bucket": "skipping", "state": "NOT_MEASURED"}]
    assert (probe["test_mode"], probe["test_seconds"]) == ("targeted", 0.0)
    assert probe["test_run_error"] == NO_TARGETED_TESTS_REASON
    assert seams.measure.calls == [((str(tmp_path),), {"targeted": (SORTED_CHANGED, [])})]
    assert seams.failure_loop.calls == []


def test_flag_on_gate_passing_targeted_local_tests_without_ci_is_not_measured(tmp_path, seams):
    seams.measure.result = _measured(1.0, mode="targeted", seconds=1.2)
    gate, probe = _gate(_context(tmp_path, targeted=True), str(tmp_path)), _local_probe()

    rate, failed = gate.evidence(probe)
    blocked = apply_local_test_evidence(probe, failed, rate, False, True)

    assert (rate, failed, blocked) == (1.0, False, True)
    assert (probe["measured"], probe["all_passed"]) == (False, False)
    assert probe["checks"] == [{"name": "local_tests", "bucket": "skipping", "state": "NOT_MEASURED"}]


def test_review_test_request_returns_empty_targeted_selection_when_changed_paths_lookup_fails(tmp_path):
    context = _context(tmp_path, targeted=True)

    request = targeted_local_tests._review_test_request(context, str(tmp_path), changed_paths_since=lambda *_: None)

    assert request == {"targeted": ([], [])}


def test_flag_on_gate_failing_targeted_run_is_a_failed_result(tmp_path, seams):
    seams.measure.result = _measured(0.8, exit_code=1, mode="targeted", seconds=2.0)
    probe = _local_probe()

    assert _gate(_context(tmp_path, targeted=True), str(tmp_path)).evidence(probe) == (0.8, True)
    assert len(seams.failure_loop.calls) == 1
    assert (probe["test_mode"], probe["test_seconds"]) == ("targeted", 2.0)


def _with_stage_3(context: FlowContext, **recorded: Any) -> FlowContext:
    payload = {"head_sha": HEAD, "exit_code": 0, "test_pass_rate": 1.0, **recorded}
    context.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=payload)
    return context


@pytest.mark.parametrize(
    ("review_targeted", "recorded", "mode"),
    [
        (True, {"test_mode": "targeted", "test_seconds": 4.0}, "targeted"),
        (True, {"test_mode": "full", "test_seconds": 90.0}, "full"),
        (True, {}, "full"),
        (False, {"test_mode": "full"}, "full"),
        (False, {}, "full"),
    ],
)
def test_evidence_from_stage_3_records_the_mode_of_that_run_and_costs_no_review_seconds(
    tmp_path, seams, review_targeted, recorded, mode
):
    context = _with_stage_3(_context(tmp_path, targeted=review_targeted), **recorded)
    probe = _local_probe()

    assert _gate(context, str(tmp_path)).evidence(probe) == (1.0, False)

    assert seams.measure.calls == []
    assert (probe["test_source"], probe["test_mode"], probe["test_seconds"]) == ("stage_3", mode, 0.0)


def test_full_suite_review_never_rests_on_a_targeted_stage_3_pass(tmp_path, seams):
    seams.measure.result = _measured(1.0, seconds=61.0)
    context = _with_stage_3(_context(tmp_path, targeted=False, targeted_execute_tests=True), test_mode="targeted")
    gate, probe = _gate(context, str(tmp_path)), _local_probe()

    assert gate.needs_ci_registration() is True
    assert gate.evidence(probe) == (1.0, False)

    assert seams.measure.calls == [((str(tmp_path),), {})]
    assert (probe["test_source"], probe["test_mode"], probe["test_seconds"]) == ("review_local", "full", 61.0)


def test_evidence_from_merge_request_ci_is_recorded_as_a_full_suite_run(tmp_path, seams):
    probe = {"source": "github_cli", "total": 1, "passed": 1, "failed": 0, "pending": 0, "all_passed": True}
    gate = local_tests._ReviewTestGate(_context(tmp_path, targeted=True), str(tmp_path), pr_head=lambda _target: HEAD)

    assert gate.evidence(probe) == (1.0, False)

    assert seams.measure.calls == []
    assert (probe["test_source"], probe["test_mode"], probe["test_seconds"]) == ("ci_head", "full", 0.0)


def test_dry_run_gate_records_no_test_run(tmp_path, seams):
    probe = _local_probe()

    _gate(_with_stage_3(_context(tmp_path, targeted=True, dry_run=True)), str(tmp_path)).evidence(probe)

    assert seams.measure.calls == []
    assert "test_mode" not in probe
    assert "test_seconds" not in probe


def test_a_head_that_carries_an_earlier_measurement_reports_no_seconds_again(tmp_path, seams, monkeypatch):
    seams.measure.result = _measured(1.0, mode="targeted", seconds=2.5)
    gate = _gate(_context(tmp_path, targeted=True), str(tmp_path))
    first, same_iteration, later_iteration = _local_probe(), _local_probe(), _local_probe()

    gate.evidence(first)
    gate.evidence(same_iteration)
    gate.advance_ledger_head(HEAD, "ledger-head")
    monkeypatch.setattr(local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="ledger-head\n"))
    assert gate.evidence(later_iteration) == (1.0, False)

    assert len(seams.measure.calls) == 1
    assert (first["test_seconds"], same_iteration["test_seconds"]) == (2.5, 2.5)
    assert (later_iteration["test_source"], later_iteration["test_mode"]) == ("review_local", "targeted")
    assert later_iteration["test_seconds"] == 0.0


@pytest.mark.parametrize(("targeted", "request_kwargs"), [(False, {}), (True, {"targeted": (SORTED_CHANGED, [])})])
def test_failure_loop_reruns_the_same_selection(tmp_path, seams, targeted, request_kwargs):
    seams.measure.result = _measured(0.8, exit_code=1)
    loop = local_tests._default_review_failure_loop(str(tmp_path), _context(tmp_path, targeted=targeted))

    assert loop.ports.run_selection() == (seams.measure.result, "tail")
    assert seams.measure.calls == [((str(tmp_path),), request_kwargs)]


@pytest.mark.parametrize(
    ("ci_status", "fields"),
    [
        ({"test_mode": "targeted", "test_seconds": 4.5}, {"test_mode": "targeted", "test_seconds": 4.5}),
        ({"test_mode": "targeted"}, {"test_mode": "targeted", "test_seconds": 0.0}),
        ({"test_mode": "targeted", "test_seconds": True}, {"test_mode": "targeted", "test_seconds": 0.0}),
        ({"test_mode": "targeted", "test_seconds": -1.0}, {"test_mode": "targeted", "test_seconds": 0.0}),
        ({"test_mode": "full", "test_seconds": 4.5}, {"test_mode": "full", "test_seconds": 4.5}),
        ({"test_mode": "full", "test_seconds": 0.0}, {}),
        ({"test_mode": "full"}, {}),
        ({"test_mode": "TARGETED", "test_seconds": 4.5}, {}),
        ({"test_mode": ["targeted"]}, {}),
        ({}, {}),
    ],
)
def test_iteration_row_carries_a_targeted_run_always_and_a_full_run_only_when_it_cost_seconds(ci_status, fields):
    state = _ReviewLoopState(first_label=1, last_label=2, budget=2, iteration=1)
    historical = loop_runtime._build_iteration_action_record(state, "feat/a", "", "ACT-REV-1", "REV-1")
    state.last_ci_status = ci_status

    record = loop_runtime._build_iteration_action_record(state, "feat/a", "", "ACT-REV-1", "REV-1")

    assert targeted_local_tests._iteration_test_run(ci_status) == fields
    assert {key: record[key] for key in fields} == fields
    position = list(historical).index("review_convergence") + 1
    assert list(record) == [*list(historical)[:position], *fields, *list(historical)[position:]]


@pytest.mark.parametrize(
    ("test_run", "kept", "logged"),
    [
        ({"test_mode": "targeted", "test_seconds": 3.26}, True, None),
        ({"test_mode": "targeted", "test_seconds": 0.0}, True, None),
        ({"test_mode": "targeted"}, True, None),
        ({"test_mode": "targeted", "test_seconds": "3.26"}, True, None),
        (
            {"test_mode": "targeted", "test_seconds": 0.0, "test_run_error": NO_TARGETED_TESTS_REASON},
            False,
            f"iteration 4 tests not measured: {NO_TARGETED_TESTS_REASON}.",
        ),
        ({"test_mode": "full", "test_seconds": 90.0, "test_run_error": "ignored for a full run"}, True, None),
        ({"test_mode": "everything", "test_run_error": "not an allowed mode"}, True, None),
        ({}, True, None),
    ],
)
def test_host_drops_the_resolver_test_summary_only_for_an_unmeasured_targeted_run(test_run, kept, logged):
    context = FlowContext()

    summary = targeted_local_tests._resolver_test_summary(context, 4, test_run, "12 passed")

    assert summary == ("12 passed" if kept else None)
    assert [line.split("Resolver ", 1)[1] for line in context.logs] == ([logged] if logged else [])


@pytest.mark.parametrize(
    ("test_run", "summary"),
    [
        ({"test_mode": "targeted", "test_seconds": 0.0, "test_run_error": NO_TARGETED_TESTS_REASON}, None),
        ({"test_mode": "targeted", "test_seconds": 1.5}, "3 passed"),
        ({}, "3 passed"),
    ],
)
def test_resolver_dispatch_never_reports_an_unmeasured_targeted_head_as_verified(
    tmp_path, monkeypatch, test_run, summary
):
    def fake_dispatch(_ctx: FlowContext, _role: str, _args: list[str], *, result_file: str) -> int:
        result = {RESOLVER_RESULT_MARKER: True, "dispositions": [], "head_sha": "new-head", "tests_passed": True}
        Path(result_file).write_text(json.dumps({**result, "test_summary": "3 passed", **test_run}), encoding="utf-8")
        return 0

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("sandbox_executor.flow.review.resolver._dispatch_role", fake_dispatch)
    monkeypatch.setattr("sandbox_executor.flow.review.resolver._push_resolver_head", lambda *_a: (True, None))
    context = _context(tmp_path, targeted=True, skip_push=True)
    target = ReviewTarget(raw="feature", head_branch="feature", head_sha="old-head")

    outcome = _dispatch_review_resolver(context, target, 2, ResolverInput(findings=[_finding("src/pkg/a.py")]))

    assert (outcome.error, outcome.head_sha, outcome.tests_passed) == (None, "new-head", True)
    assert outcome.test_summary == summary


def test_targeted_tree_verification_lints_then_measures_and_never_runs_the_full_suite(tmp_path, seams):
    seams.measure.result = _measured(1.0, mode="targeted", seconds=1.0)

    verdict = _verify_targeted_tree(seams.measure, str(tmp_path))

    assert verdict == _ConsolidatedTreeVerdict(True, True)
    assert seams.lint == [(LINT, str(tmp_path))]
    assert seams.measure.calls == [((str(tmp_path),), {})]
    assert consolidated_verification.full_suite_slot.calls == []
    assert FULL_SUITE not in [args for args, _cwd in seams.lint]


def test_targeted_tree_verification_stops_at_a_lint_failure(tmp_path, seams):
    seams.lint_exit = 1

    verdict = _verify_targeted_tree(seams.measure, str(tmp_path))

    assert (verdict.lint_passed, verdict.tests_passed, verdict.step) == (False, False, "uv run task lint")
    assert "lint output" in verdict.output_tail
    assert seams.measure.calls == []


@pytest.mark.parametrize(
    ("measurement", "tail"),
    [
        (_measured(0.5, exit_code=1), "tail"),
        (_measured(0.9), "tail"),
        (_measured(None, 127, "uv was not found on PATH"), "uv was not found on PATH"),
    ],
)
def test_targeted_tree_verification_fails_on_a_failing_or_unrunnable_selection(tmp_path, seams, measurement, tail):
    seams.measure.result = measurement

    verdict = _verify_targeted_tree(seams.measure, str(tmp_path))

    assert verdict == _ConsolidatedTreeVerdict(False, False, "targeted tests", tail)
    assert [args for args, _cwd in seams.lint] == [LINT]


def test_targeted_tree_verification_with_no_selected_test_consolidates_as_not_measured(tmp_path, seams):
    seams.measure.result = NOT_MEASURED

    verdict = _verify_targeted_tree(seams.measure, str(tmp_path))

    assert verdict == _ConsolidatedTreeVerdict(True, True, tests_measured=False)
    assert [args for args, _cwd in seams.lint] == [LINT]
    assert consolidated_verification.full_suite_slot.calls == []


def test_flag_off_keeps_the_full_suite_tree_verifier(tmp_path, seams):
    verifier = streaming_dispatch._consolidated_tree_verifier(_context(tmp_path, targeted=False), [_finding("a.py")])

    assert verifier is _verify_consolidated_tree
    assert seams.reader.calls == []


def test_flag_on_tree_verifier_selects_from_the_changed_paths_and_the_finding_paths(tmp_path, seams):
    seams.measure.result = _measured(1.0, mode="targeted", seconds=1.0)
    findings = [_finding("tests/test_b.py"), _finding("src/pkg/a.py"), _finding(""), _finding("tests/test_b.py")]
    tree = str(tmp_path / "consolidated")

    verdict = streaming_dispatch._consolidated_tree_verifier(_context(tmp_path, targeted=True), findings)(tree)

    assert verdict == _ConsolidatedTreeVerdict(True, True)
    assert seams.reader.calls == [((tree, "release"), {})]
    assert seams.measure.calls == [((tree,), {"targeted": (SORTED_CHANGED, ["src/pkg/a.py", "tests/test_b.py"])})]
    assert seams.lint == [(LINT, tree)]


@pytest.mark.parametrize(("tests_measured", "logged"), [(False, [NOT_MEASURED_LOG]), (True, [])])
def test_coordinator_logs_a_consolidated_tree_that_measured_no_test(tmp_path, monkeypatch, tests_measured, logged):
    context = _context(tmp_path, targeted=True)
    target = ReviewTarget(raw="feature", head_branch="feature", head_sha="base-head", base_branch="main")
    verdict = _ConsolidatedTreeVerdict(True, True, tests_measured=tests_measured)
    config = _StreamingConfig(
        context=context,
        target=target,
        iteration=1,
        ci_inputs=_ci_inputs(),
        run_resolver_fn=_Recorder(),
        push_fn=_Recorder((True, None)),
        verify_fn=lambda _tree: verdict,
    )

    def consolidate(request: Any, verify: Any) -> tuple[str, tuple[str, ...], str | None]:
        return ("new-head" if verify(request.repo_dir).tests_passed else "base-head"), ("issue-1",), None

    monkeypatch.setattr(streaming_dispatch, "_is_commit", lambda *_a: True)
    monkeypatch.setattr(streaming_dispatch, "_consolidate_with_verification", consolidate)

    assert _StreamingCoordinator(config)._head_and_consolidation([]) == ("new-head", ("issue-1",), None)
    assert [line.split("] ", 1)[1] for line in context.logs if "Consolidated tree" in line] == logged


def test_verdict_default_keeps_existing_verdicts_measured():
    fields = {field.name: field.default for field in dataclasses.fields(_ConsolidatedTreeVerdict)}

    assert fields["tests_measured"] is True
    assert _ConsolidatedTreeVerdict(True, True) == _ConsolidatedTreeVerdict(True, True, "", "", True)


PROBE = TargetProbe("origin/main", "theirs-sha", "ours-sha", "base-sha", True)
HISTORICAL_PAYLOAD_KEYS = ["paths", "merge_base", "ours_sha", "theirs_sha", "target_ref", "intent", "plan_path", "tier"]
UNCHANGED = SyncResult("unchanged", "", "", "")
FLOW_BRANCH = "I-1-x/P-2-a-b/E-3-a-b/_"


class _VerdictDispatcher:
    def __init__(self, verdict: dict[str, Any]) -> None:
        self.verdict = verdict
        self.payload_texts: list[str] = []

    def __call__(self, _role: str, _agent: str, _model: str, _args: list[str], **options: Any) -> int:
        result_file = Path(options["result_file"])
        self.payload_texts.append(result_file.read_text(encoding="utf-8"))
        result_file.write_text(json.dumps(self.verdict), encoding="utf-8")
        return 0


@pytest.fixture
def conflict_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Try:
    accepted = SimpleNamespace(tampered=False, ok=True, test_edits=[], reason="")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(conflict_resolver_role, "check_attempt", lambda *_a: accepted)
    monkeypatch.setattr(conflict_resolver_role, "stage_resolution", lambda *_a: "")
    return _Try(str(tmp_path), ["src/pkg/a.py"], PROBE, "claude-haiku-4-5", 1, MergeSnapshot("", frozenset(), "", ""))


def test_conflict_resolver_payload_gains_the_key_only_when_targeted(tmp_path, conflict_attempt):
    dispatcher = _VerdictDispatcher({"verdict": "resolved", "test_exit": 0})
    context = FlowContext(repo_dir=str(tmp_path), token_reduce=False, agent="claude-agent", dispatcher=dispatcher)

    _ConflictCodeResolver(context)._dispatch(conflict_attempt)
    _ConflictCodeResolver(context, targeted_tests=True)._dispatch(conflict_attempt)

    full_text, targeted_text = dispatcher.payload_texts
    assert list(json.loads(full_text)) == HISTORICAL_PAYLOAD_KEYS
    assert full_text == json.dumps({key: json.loads(targeted_text)[key] for key in HISTORICAL_PAYLOAD_KEYS}, indent=2)
    assert json.loads(targeted_text) == {**json.loads(full_text), "targeted_tests": True}


@pytest.mark.parametrize(
    ("targeted", "verdict", "test_result"),
    [
        (True, {"verdict": "resolved", "lint_exit": 0, "test_exit": None}, "not measured"),
        (True, {"verdict": "resolved", "lint_exit": 0}, "not measured"),
        (True, {"verdict": "resolved", "lint_exit": 0, "test_exit": 0}, "passed"),
        (False, {"verdict": "resolved", "lint_exit": 0, "test_exit": 0}, "passed"),
        (False, {"verdict": "resolved"}, "passed"),
    ],
)
def test_a_targeted_conflict_verdict_that_ran_no_test_is_recorded_as_not_measured(
    tmp_path, conflict_attempt, targeted, verdict, test_result
):
    context = FlowContext(
        repo_dir=str(tmp_path), token_reduce=False, agent="claude-agent", dispatcher=_VerdictDispatcher(verdict)
    )

    resolution, escalate = _ConflictCodeResolver(context, targeted)._attempt(conflict_attempt)

    assert (resolution.resolved, resolution.test_result, escalate) == (True, test_result, False)


@pytest.mark.parametrize(
    ("switches", "stage", "targeted"),
    [
        ({"targeted_execute_tests": True}, FlowStage.EXECUTE, True),
        ({"targeted_review_tests": True}, FlowStage.EXECUTE, False),
        ({"targeted_review_tests": True}, FlowStage.REVIEW, True),
        ({"targeted_execute_tests": True}, FlowStage.REVIEW, False),
        ({"targeted_execute_tests": True, "targeted_review_tests": True}, FlowStage.PLAN, True),
        ({}, FlowStage.PLAN, False),
        ({}, FlowStage.EXECUTE, False),
    ],
)
def test_stage_boundary_sync_builds_the_conflict_resolver_with_the_flag_of_its_stage(
    tmp_path, monkeypatch, switches, stage, targeted
):
    synced = _Recorder(UNCHANGED)
    context = FlowContext(repo_dir=str(tmp_path), token_reduce=False, **switches)
    monkeypatch.setattr(target_sync_hooks, "_syncable_target_sha", lambda *_a: True)
    monkeypatch.setattr(target_sync_hooks, "_active_branch_ref", lambda *_a: (FLOW_BRANCH, "refs/heads/flow"))
    monkeypatch.setattr(target_sync_hooks, "_preflight_sync", lambda *_a, **_k: (PROBE, None))
    monkeypatch.setattr(target_sync_hooks, "_checkout_after_salvage", lambda *_a: ("", False, None))
    monkeypatch.setattr(target_sync_hooks, "_restore_checked_out_branch", lambda *_a: None)
    monkeypatch.setattr(target_sync_hooks, "_sync_after_salvage", synced)

    assert target_sync_hooks.at_stage_boundary(context, stage, SyncBoundary.STAGE_START) is None

    [((_context, _stage, request, _probe), _options)] = synced.calls
    assert request.code_resolver == _ConflictCodeResolver(context, targeted)


@pytest.mark.parametrize(
    ("switches", "boundary", "targeted"),
    [
        ({"targeted_review_tests": True}, SyncBoundary.TURN, True),
        ({"targeted_execute_tests": True}, SyncBoundary.TURN, False),
        ({"targeted_execute_tests": True, "targeted_review_tests": True}, SyncBoundary.CALIBRATE, True),
        ({}, SyncBoundary.CALIBRATE, False),
        ({}, SyncBoundary.PUSH, False),
    ],
)
def test_review_sync_builds_the_conflict_resolver_with_the_review_flag(
    tmp_path, monkeypatch, switches, boundary, targeted
):
    synced = _Recorder(UNCHANGED)
    context = FlowContext(repo_dir=str(tmp_path), token_reduce=False, **switches)
    monkeypatch.setattr(sync_points, "_precheck_review_sync", lambda *_a: None)
    monkeypatch.setattr(sync_points, "probe_target", lambda *_a: PROBE)
    monkeypatch.setattr(sync_points, "_settled_sync_result", lambda *_a: None)
    monkeypatch.setattr(sync_points, "_commit_pending_ledger_rows", lambda *_a, **_k: False)
    monkeypatch.setattr(sync_points, "sync_with_target", synced)
    monkeypatch.setattr(target_sync_hooks, "_checkout_active_branch", lambda *_a: ("", False, None))
    monkeypatch.setattr(target_sync_hooks, "_restore_checked_out_branch", lambda *_a: None)

    assert sync_points.sync_review_head(context, FLOW_BRANCH, "main", boundary) == UNCHANGED

    [((request,), _options)] = synced.calls
    assert request.code_resolver == _ConflictCodeResolver(context, targeted)


@pytest.mark.parametrize("scan_exit", [0, 1])
def test_documentation_only_scan_run_records_the_targeted_mode_and_its_seconds(tmp_path, monkeypatch, scan_exit):
    readings = [10.0, 12.5]
    monkeypatch.setattr(review_loop_verify, "time", SimpleNamespace(monotonic=lambda: readings.pop(0)))
    monkeypatch.setattr(review_loop_verify, "_documentation_only_change", lambda *_args: ["docs/guide.md"])
    monkeypatch.setattr(review_loop_verify, "_repo_wide_scan_tests", lambda _repo: ["tests/test_scan.py"])
    monkeypatch.setattr(review_loop_verify, "_register_untracked", lambda *_args: None)
    monkeypatch.setattr(review_loop_verify, "frozen_env", lambda cwd: {})
    scan = subprocess.CompletedProcess(["pytest"], scan_exit, stdout="scan output", stderr="")
    callbacks = review_loop_verify.VerifyCallbacks(
        lambda *_a, **_k: scan, lambda *_a, **_k: None, lambda *_a, **_k: None
    )
    tests = ReviewTestRun()

    verified = review_loop_verify._verify_tests(str(tmp_path), None, callbacks=callbacks, test_run=tests)

    assert verified[:2] == (True, scan_exit == 0)
    assert tests.outcome_fields() == {"test_mode": "targeted", "test_seconds": 2.5}
