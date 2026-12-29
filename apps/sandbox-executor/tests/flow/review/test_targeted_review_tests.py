from __future__ import annotations

import dataclasses
import functools
import json
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.targeted_test_mode import NO_TARGETED_TESTS_REASON, NOT_MEASURED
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
from sandbox_executor.git import run_git
from sandbox_executor.resolver_result import RESOLVER_RESULT_MARKER
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.review.test_consolidated_tree_verification import UNIT, _check, _ci_inputs
from tests.flow.review.test_streaming_rules import _BRANCH, _commit_resolver, _findings_for, _init_repo

HEAD = "review-head"
CHANGED = frozenset({"src/pkg/b.py", "src/pkg/a.py"})
SORTED_CHANGED = ["src/pkg/a.py", "src/pkg/b.py"]
LINT, FULL_SUITE = ("uv", "run", "task", "lint"), ("uv", "run", "task", "test")
UNTESTED_CODE_FIX = "no test was selected for a fix that changes code, so tests were not measured"
UNMEASURED_TARGETED_RUN = {"test_mode": "targeted", "test_seconds": 0.0, "test_run_error": "tests not measured"}
CI_FINDING = "FIND-CI-001-RUN"
SEED = {
    "pkg_a.py": "A = 1\n",
    "pkg_b.py": "B = 1\n",
    "shared.py": "SHARED = 1\n",
    "tests/test_pkg_a.py": "import pkg_a\n",
    "tests/test_pkg_b.py": "import pkg_b\n",
}
OVER_LIMIT_TESTS = {f"tests/wide/test_wide_{number:03}.py": "import shared\n" for number in range(101)}
BREAK_A, EDIT_B, LONELY = ("pkg_a.py", "A = BROKEN\n"), ("pkg_b.py", "B = 2\n"), ("lonely.py", "changed\n")
TEST_A, TEST_B = "tests/test_pkg_a.py", "tests/test_pkg_b.py"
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


def _commit_fix(repo: Path, rel: str) -> str:
    resolve = _commit_resolver({"R1": (rel, "changed\n")})
    return resolve(findings=_findings_for([("R1", rel)]), worktree=str(repo)).head_sha


@pytest.mark.parametrize("fixed_file", ["docs/guide.md", "NOTES.markdown", "README", "docs/logs/session.raw"])
def test_targeted_tree_verification_with_no_selected_test_consolidates_as_not_measured(tmp_path, seams, fixed_file):
    seams.measure.result = NOT_MEASURED
    repo, _seed = _init_repo(tmp_path, SEED)
    _commit_fix(repo, fixed_file)

    verdict = _verify_targeted_tree(seams.measure, str(repo))

    assert verdict == _ConsolidatedTreeVerdict(True, True, tests_measured=False)
    assert verdict.reported_test_run() == UNMEASURED_TARGETED_RUN
    assert [args for args, _cwd in seams.lint] == [LINT]
    assert consolidated_verification.full_suite_slot.calls == []


@pytest.mark.parametrize(
    "fixed_file",
    [
        "docs/conf.py",
        "docs/site.yaml",
        "docs/.env",
        "apps/docs/index.ts",
        "settings.json",
        "setup.cfg",
        "holon-config/rules.md",
    ],
)
def test_targeted_tree_verification_refuses_an_unmeasured_fix_that_changes_code(tmp_path, seams, fixed_file):
    seams.measure.result = NOT_MEASURED
    repo, _seed = _init_repo(tmp_path, SEED)
    _commit_fix(repo, "docs/guide.md")
    _commit_fix(repo, fixed_file)

    verdict = _verify_targeted_tree(seams.measure, str(repo))

    assert verdict == _ConsolidatedTreeVerdict(False, False, "targeted tests", UNTESTED_CODE_FIX, False)
    assert verdict.reported_test_run() == UNMEASURED_TARGETED_RUN
    assert consolidated_verification.full_suite_slot.calls == []


@pytest.mark.parametrize("is_repository", [True, False])
def test_targeted_tree_verification_refuses_an_unmeasured_fix_whose_files_cannot_be_read(
    tmp_path, seams, is_repository
):
    seams.measure.result = NOT_MEASURED
    tree = _init_repo(tmp_path, SEED)[0] if is_repository else tmp_path

    verdict = _verify_targeted_tree(seams.measure, str(tree))

    assert (verdict.tests_passed, verdict.step, verdict.tests_measured) == (False, "targeted tests", False)
    assert verdict.output_tail == "the files of the fix could not be read, so tests were not measured"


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


@pytest.mark.parametrize(
    ("selected", "requested"),
    [
        ([TEST_A], ["named.py", "pkg_a.py", *SORTED_CHANGED]),
        ([], ["named.py", "pkg_a.py"]),
    ],
)
def test_streamed_request_asks_the_union_first_and_falls_back_to_the_fix_files_and_finding_paths(
    tmp_path, selected, requested
):
    repo, _seed = _init_repo(tmp_path, SEED)
    _commit_fix(repo, "docs/guide.md")
    _commit_fix(repo, "pkg_a.py")
    select = _Recorder(selected)

    request = targeted_local_tests._review_test_request(
        _context(tmp_path, targeted=True),
        str(repo),
        ["named.py"],
        changed_paths_since=lambda *_: CHANGED,
        select=select,
    )

    assert request == {"targeted": (requested, [])}
    assert select.calls == [((str(repo), ["named.py", "pkg_a.py", *SORTED_CHANGED], []), {})]


def test_review_gate_request_holds_the_branch_paths_and_no_file_of_the_last_commit(tmp_path):
    repo, _seed = _init_repo(tmp_path, SEED)
    _commit_fix(repo, "pkg_a.py")
    select = _Recorder([TEST_A])
    streamed = functools.partial(
        targeted_local_tests._review_test_request, changed_paths_since=lambda *_: CHANGED, select=select
    )

    request = targeted_local_tests._gate_test_request(
        streamed, _context(tmp_path, targeted=True), str(repo), deferred_shortcut=True
    )

    assert request == {"targeted": (SORTED_CHANGED, [])}
    assert select.calls == []


@pytest.mark.parametrize(
    "ask",
    [
        lambda context, repo_dir: _gate(context, repo_dir).evidence(_local_probe()),
        lambda context, repo_dir: local_tests._default_review_failure_loop(repo_dir, context).ports.run_selection(),
    ],
    ids=["gate", "failure-loop"],
)
def test_review_gate_with_a_deferred_suite_asks_the_empty_selection_and_reads_no_changed_path(
    tmp_path, seams, monkeypatch, ask
):
    seams.measure.result = NOT_MEASURED
    monkeypatch.setattr(targeted_local_tests, "background_suite_deferred", lambda _context: True)

    ask(_context(tmp_path, targeted=True), str(tmp_path))

    assert seams.measure.calls == [((str(tmp_path),), {"targeted": ([], [])})]
    assert seams.reader.calls == []


def test_streamed_caller_with_a_deferred_suite_still_reads_the_changed_paths(tmp_path, seams, monkeypatch):
    seams.measure.result = _measured(1.0, mode="targeted", seconds=1.0)
    monkeypatch.setattr(targeted_local_tests, "background_suite_deferred", lambda _context: True)
    context, tree = _context(tmp_path, targeted=True), str(tmp_path / "consolidated")

    verdict = streaming_dispatch._consolidated_tree_verifier(context, [_finding("src/pkg/a.py")])(tree)
    unswitched = targeted_local_tests._gate_test_request(
        local_tests._targeted_request, context, tree, deferred_shortcut=False
    )

    assert verdict == _ConsolidatedTreeVerdict(True, True)
    assert seams.measure.calls == [((tree,), {"targeted": (SORTED_CHANGED, ["src/pkg/a.py"])})]
    assert unswitched == {"targeted": (SORTED_CHANGED, [])}
    assert seams.reader.calls == [((tree, "release"), {})] * 2


def _breaks(tree: Path, test_file: str) -> bool:
    covered = tree / Path(test_file).name.removeprefix("test_")
    return covered.is_file() and "BROKEN" in covered.read_text(encoding="utf-8")


class _StubPytest:
    def __init__(self) -> None:
        self.selections: list[list[str]] = []

    def __call__(
        self, argv: Sequence[str], cwd: str, _timeout: float, _env: Any = None
    ) -> subprocess.CompletedProcess[str]:
        named = sorted({argument.split("::", 1)[0] for argument in argv})
        files = [name for name in named if name.endswith(".py") and (Path(cwd) / name).is_file()]
        if "--collect-only" in argv:
            return subprocess.CompletedProcess(argv, 0, "".join(f"{file}::test_unit\n" for file in files), "")
        self.selections.append(files)
        failed = [file for file in files if _breaks(Path(cwd), file)]
        counts = [f"{len(failed)} failed"] * bool(failed) + [f"{len(files) - len(failed)} passed"] * (failed != files)
        report = [*(f"FAILED {file}::test_unit - AssertionError" for file in failed), f"{', '.join(counts)} in 0.01s"]
        return subprocess.CompletedProcess(argv, 1 if failed else 0, "\n".join(report), "")


@dataclasses.dataclass(frozen=True)
class _FixRound:
    named: dict[str, str]
    edits: dict[str, tuple[str, str]]
    target_known: bool = True
    over_limit: bool = False
    suite_deferred: bool = False


def _round_repo(tmp_path: Path, fix: _FixRound) -> tuple[Path, str]:
    repo, head = _init_repo(tmp_path, {**SEED, **(OVER_LIMIT_TESTS if fix.over_limit else {})})
    if not fix.target_known:
        return repo, head
    run_git(["branch", "main"], cwd=str(repo))
    return repo, _commit_fix(repo, "shared.py")


def _stub_lint(args: Sequence[str], cwd: str, **_kw: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args, int((Path(cwd) / "unlinted.py").exists()), "", "")


@pytest.fixture
def streamed_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[_FixRound], SimpleNamespace]:
    session = _StubPytest()
    summary_runner = functools.partial(local_tests.ShortSummaryRunner, session)
    monkeypatch.setattr("sandbox_executor.entrypoint.test_failure_loop.ShortSummaryRunner", summary_runner)
    monkeypatch.setattr(local_tests, "ShortSummaryRunner", summary_runner)
    monkeypatch.setattr(local_tests, "run_measurement", local_tests._measure_with_short_summary)
    monkeypatch.setattr(local_tests, "run_in_process_group", session)
    monkeypatch.setattr(local_tests, "run_failing_ids", functools.partial(local_tests.run_failing_ids, session=session))
    monkeypatch.setattr(consolidated_verification, "_runner", _stub_lint)

    def run(fix: _FixRound) -> SimpleNamespace:
        monkeypatch.setattr(targeted_local_tests, "background_suite_deferred", lambda _context: fix.suite_deferred)
        repo, head = _round_repo(tmp_path, fix)
        context = FlowContext(
            repo_dir=str(repo), target_worktree=str(repo), execution_branch=_BRANCH, targeted_review_tests=True
        )
        findings = _findings_for(list(fix.named.items()))
        status = {"source": "github_cli", "checks": [_check(UNIT)] if CI_FINDING in fix.edits else []}
        push = _Recorder((True, None))
        config = _StreamingConfig(
            context=context,
            target=ReviewTarget(raw=_BRANCH, head_branch=_BRANCH, head_sha=head, base_branch="main"),
            iteration=1,
            ci_inputs=_ci_inputs(lambda: status),
            run_resolver_fn=_commit_resolver(fix.edits),
            push_fn=push,
            verify_fn=streaming_dispatch._consolidated_tree_verifier(context, findings),
        )
        coordinator = _StreamingCoordinator(config)
        outcome, *_rest = coordinator.run(status, findings)
        dispositions = {row.id: row.disposition for row in outcome.dispositions}
        dropped = [finding_id for drop in coordinator.dropped_patches for finding_id in drop.finding_ids]
        logs = [line.split("] ", 1)[1] for line in context.logs]
        return SimpleNamespace(
            outcome=outcome,
            repo=repo,
            pushes=push.calls,
            dispositions=dispositions,
            dropped=dropped,
            logs=logs,
            selections=session.selections,
        )

    return run


@pytest.mark.parametrize(
    ("fix", "first_selection", "dispositions"),
    [
        pytest.param(
            _FixRound({"R1": "pkg_a.py"}, {"R1": BREAK_A}, suite_deferred=True), [TEST_A], {"R1": "open"}, id="deferred"
        ),
        pytest.param(
            _FixRound({"R1": ""}, {"R1": BREAK_A}, target_known=False), [TEST_A], {"R1": "open"}, id="unreadable-branch"
        ),
        pytest.param(
            _FixRound({}, {CI_FINDING: BREAK_A}, suite_deferred=True),
            [TEST_A],
            {CI_FINDING: "open"},
            id="deferred-failed-check-only",
        ),
        pytest.param(
            _FixRound({"R1": "pkg_b.py"}, {"R1": ("pkg_b.py", "B = 2\n"), CI_FINDING: BREAK_A}, target_known=False),
            [TEST_A, TEST_B],
            {"R1": "applied", CI_FINDING: "open"},
            id="unreadable-branch-finding-names-another-file",
        ),
        pytest.param(
            _FixRound({"R1": "pkg_a.py"}, {"R1": BREAK_A}, over_limit=True), [TEST_A], {"R1": "open"}, id="over-limit"
        ),
        pytest.param(
            _FixRound({"R1": TEST_B}, {"R1": BREAK_A}, over_limit=True),
            [TEST_A, TEST_B],
            {"R1": "open"},
            id="over-limit-finding-names-a-test-file",
        ),
    ],
)
def test_a_fix_that_breaks_a_test_its_own_path_selects_is_never_pushed(
    streamed_round, fix, first_selection, dispositions
):
    result = streamed_round(fix)

    landed = [finding_id for finding_id, disposition in dispositions.items() if disposition == "applied"]
    assert result.selections[0] == first_selection
    assert result.dispositions == dispositions
    assert result.dropped == [finding_id for finding_id in dispositions if finding_id not in landed]
    assert (result.repo / "pkg_a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert (result.outcome.pushed, len(result.pushes)) == (bool(landed), len(landed))
    assert landed or f"FAILED {TEST_A}::test_unit" in result.outcome.error


@pytest.mark.parametrize(
    "fixed_files",
    [
        ["lonely.py"],
        ["holon-config/rules.md"],
        ["settings.yaml"],
        ["settings.json"],
        ["prompts/review.template.md"],
        ["docs/conf.py"],
        ["docs/guide.md", "lonely.py"],
    ],
)
def test_a_code_fix_with_no_selectable_test_is_not_pushed_and_its_finding_stays_open(streamed_round, fixed_files):
    findings = {f"R{number}": path for number, path in enumerate(fixed_files, 1)}
    result = streamed_round(_FixRound(findings, {key: (path, "changed\n") for key, path in findings.items()}))

    assert (result.outcome.pushed, result.pushes, result.selections) == (False, [], [])
    assert result.dispositions == dict.fromkeys(findings, "open")
    assert result.dropped == list(findings)
    assert result.outcome.error == f"targeted tests failed on the consolidated tree: {UNTESTED_CODE_FIX}"
    assert NOT_MEASURED_LOG in result.logs
    assert not any((result.repo / path).exists() for path in fixed_files)


@pytest.mark.parametrize("fixed_files", [["docs/guide.md"], ["NOTES.md"], ["docs/guide.md", "NOTES.md"]])
def test_a_documentation_only_fix_lands_as_not_measured(streamed_round, fixed_files):
    findings = {f"R{number}": path for number, path in enumerate(fixed_files, 1)}
    result = streamed_round(_FixRound(findings, {key: (path, "changed\n") for key, path in findings.items()}))

    assert (result.outcome.pushed, len(result.pushes), result.selections) == (True, 1, [])
    assert result.dispositions == dict.fromkeys(findings, "applied")
    assert result.dropped == []
    assert NOT_MEASURED_LOG in result.logs
    assert all((result.repo / path).read_text(encoding="utf-8") == "changed\n" for path in fixed_files)


@pytest.mark.parametrize(
    ("edits", "named", "first", "landed"),
    [
        ({"R2": LONELY}, {}, "targeted tests", []),
        ({"R2": ("docs/guide.md", "changed\n")}, {}, "", ["R2"]),
        ({"R2": EDIT_B}, {"R2": "pkg_b.py"}, "", ["R2"]),
        ({"R2": EDIT_B, "R3": LONELY, "R4": ("unlinted.py", "")}, {"R3": "shared.py"}, "uv run task lint", []),
    ],
)
def test_a_code_fix_beside_a_breaking_fix_lands_only_with_a_measured_test(streamed_round, edits, named, first, landed):
    fixes = {"R1": BREAK_A, **edits}
    result = streamed_round(_FixRound({k: v[0] for k, v in fixes.items()} | named, fixes, over_limit=bool(named)))
    files = {key: (result.repo / path, text) for key, (path, text) in fixes.items()}
    assert [key for key, (file, text) in files.items() if file.is_file() and file.read_text() == text] == landed
    assert result.dispositions == {key: "applied" if key in landed else "open" for key in fixes}
    assert (result.outcome.pushed, len(result.pushes)) == (bool(landed), int(bool(landed)))
    if not landed:
        assert result.outcome.error.startswith(f"{UNTESTED_CODE_FIX}: {first} failed on the consolidated tree: ")
        assert any(line.endswith(f"failed verification (targeted tests): {UNTESTED_CODE_FIX}.") for line in result.logs)
