from __future__ import annotations

import functools
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_failure_classify import RerunResult
from sandbox_executor.entrypoint.test_failure_loop import LoopPorts, TestFailureLoop
from sandbox_executor.entrypoint.test_failure_record import STAGE_4, record_test_failure
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.ci_evidence import _apply_guarded_test_evidence
from sandbox_executor.flow.review.head_test_evidence import _LocalTestOutcome
from sandbox_executor.git import run_git

from tests.flow.github.test_ci import TestUnmeasuredTestsStopEarly as _Harness
from tests.shallow_wrapper_helpers import checked_git

HARNESS = _Harness()
PRE_EXISTING_ID = "tests/test_base_red.py::test_known_red"
NEW_ID = "tests/test_new.py::test_introduced"
EXECUTION_BRANCH = "I-1-x/P-2-a-b/E-3-a-b/_"
BASE_RED_ERROR = "AssertionError: red on the base"
PASSING_CI_REJECTION = [
    {"id": "FIND-CI-001", "disposition": "rejected", "evidence": "tests/test_app.py::test_ok passed"}
]


def _review_repo(repo: Path, *, target_branch: str = "main") -> Path:
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_base_red.py").write_text("def test_known_red(): assert False\n")
    (repo / "tests" / "test_new.py").write_text("def test_introduced(): assert True\n")
    (repo / "app.py").write_text("VALUE = 1\n")
    checked_git(repo, "init", "-q", "-b", target_branch)
    checked_git(repo, "config", "user.name", "Review Gate Test")
    checked_git(repo, "config", "user.email", "review-gate@example.com")
    checked_git(repo, "config", "commit.gpgsign", "false")
    checked_git(repo, "add", ".")
    checked_git(repo, "commit", "-q", "-m", "base")
    checked_git(repo, "checkout", "-q", "-b", "feature")
    (repo / "app.py").write_text("VALUE = 2\n")
    checked_git(repo, "commit", "-q", "-am", "unrelated app change")
    return repo


def _pytest_output(failures: list[tuple[str, str]]) -> str:
    sections = [f"___ {test_id.rsplit('::', 1)[-1]} ___\nE   {error}" for test_id, error in failures]
    summaries = [f"FAILED {test_id} - {error}" for test_id, error in failures]
    return "\n".join([*sections, *summaries, f"{len(failures)} failed, 1 passed in 0.1s"])


def _failed_rerun(failures: list[tuple[str, str]]) -> RerunResult:
    ids = tuple(test_id for test_id, _error in failures)
    return RerunResult(passed=False, failing_ids=ids, exit_code=1, output=_pytest_output(failures))


BASE_RED_RERUN = _failed_rerun([(PRE_EXISTING_ID, BASE_RED_ERROR)])


def _failing_measurement(output: str, *, failed: int = 1, errored: int = 0) -> TestMeasurement:
    return TestMeasurement(0.5, 1, failed, errored, 1, None, output)


BASE_RED_MEASUREMENT = _failing_measurement(BASE_RED_RERUN.output)


def _context(repo: Path, stage_3_payload: dict[str, Any] | None = None) -> FlowContext:
    context = FlowContext(repo_dir=str(repo), plan_branch="I-1-x/P-2-a-b/_", execution_branch=EXECUTION_BRANCH)
    if stage_3_payload is not None:
        context.stage_results["execute"] = StageResult(
            stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=stage_3_payload
        )
    return context


def _local_tests_probe() -> dict[str, Any]:
    return {**HARNESS.LOCAL, "checks": [dict(check) for check in HARNESS.LOCAL["checks"]]}


def _guarded_evidence(gate: local_tests._ReviewTestGate) -> tuple[bool, dict[str, Any]]:
    probe = _local_tests_probe()
    tests_failed, not_measured = _apply_guarded_test_evidence(gate, probe, False, False, True)
    assert not_measured is False
    return tests_failed, probe


def _local_tests_check_passes(probe: dict[str, Any]) -> bool:
    return probe["all_passed"] is True and probe["checks"] == HARNESS.LOCAL["checks"]


def _local_tests_check_failed(probe: dict[str, Any]) -> bool:
    return probe["all_passed"] is False and probe["checks"] == [
        {"name": "local_tests", "bucket": "fail", "state": "FAILURE"}
    ]


def _evidence_log(context: FlowContext) -> str:
    return "\n".join(line for line in context.logs if "[Review Loop] Test evidence for" in line)


def _marked_stage_3_payload(head_sha: str, **overrides: Any) -> dict[str, Any]:
    return {
        "exit_code": 0,
        "head_sha": head_sha,
        "test_pass_rate": 0.5,
        "tests_passed": 1,
        "tests_failed": 1,
        "tests_errored": 0,
        "test_exit_code": 1,
        "test_source": "stage_3",
        "test_failure_classification": "pre-existing",
        "test_pre_existing_failures": [PRE_EXISTING_ID],
        **overrides,
    }


def _forbid_head_measurement(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_measurement(_repo_dir: str) -> TestMeasurement:
        raise AssertionError("the Stage 3 evidence covers this head; no head measurement is expected")

    monkeypatch.setattr(local_tests, "run_measurement", unexpected_measurement)


class _BaseRerunOnTarget:
    def __init__(self, result: RerunResult, target_ref: str) -> None:
        self.result = result
        self.target_ref = target_ref

    def __call__(self, _ids: tuple[str, ...]) -> RerunResult:
        return self.result


def _unexpected_full_rerun() -> tuple[TestMeasurement, str]:
    raise AssertionError("a blocked diagnosis starts no full re-run")


@dataclass
class _HeadRun:
    measurement: TestMeasurement = BASE_RED_MEASUREMENT
    same_env: RerunResult = BASE_RED_RERUN
    base: RerunResult = BASE_RED_RERUN
    target_ref: str = "main"
    ledger: Path = Path("executions.jsonl")
    measured_repos: list[str] = field(default_factory=list)
    diagnosed_repos: list[str] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch, ledger_root: Path) -> _HeadRun:
        self.ledger = ledger_root / "ledger" / "executions.jsonl"
        self.ledger.parent.mkdir(parents=True)
        monkeypatch.setattr(local_tests, "run_measurement", self._measure)
        monkeypatch.setattr(local_tests, "_review_failure_loop", self._failure_loop)
        return self

    def _measure(self, repo_dir: str) -> TestMeasurement:
        self.measured_repos.append(repo_dir)
        return self.measurement

    def _failure_loop(self, repo_dir: str, _context: FlowContext) -> TestFailureLoop:
        self.diagnosed_repos.append(repo_dir)
        record = functools.partial(
            record_test_failure, str(self.ledger), branch=EXECUTION_BRANCH, execution_id="E-3-a-b"
        )
        return TestFailureLoop(
            LoopPorts(
                run_selection=_unexpected_full_rerun,
                rerun_ids=lambda _ids, _env: self.same_env,
                base_rerun=_BaseRerunOnTarget(self.base, self.target_ref),
                record=record,
                stage=STAGE_4,
                head_sha=lambda: "head-under-review",
                environment=dict,
            )
        )

    def ledger_rows(self) -> list[dict[str, Any]]:
        fragments = sorted(self.ledger.parent.rglob("*.jsonl"))
        return [json.loads(line) for fragment in fragments for line in fragment.read_text().splitlines() if line]


@pytest.fixture(autouse=True)
def real_review_workspace_head(monkeypatch: pytest.MonkeyPatch, stub_review_workspace_head: None) -> None:
    monkeypatch.setattr(local_tests, "run_git", run_git)


def test_a_marked_stage_3_payload_is_not_a_failed_test_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _review_repo(tmp_path / "repo")
    _forbid_head_measurement(monkeypatch)
    context = _context(repo, _marked_stage_3_payload(checked_git(repo, "rev-parse", "HEAD")))
    gate = local_tests._ReviewTestGate(context, str(repo))

    assert gate.stage_3_evidence == (0.5, False)
    assert gate.needs_ci_registration() is False
    direct_status: dict[str, Any] = {}
    assert gate.evidence(direct_status) == (0.5, False)
    assert direct_status["pre_existing_test_failures"] == [PRE_EXISTING_ID]

    tests_failed, probe = _guarded_evidence(gate)

    assert tests_failed is False
    assert _local_tests_check_passes(probe)
    assert probe["test_source"] == "stage_3"
    assert probe["pre_existing_test_failures"] == [PRE_EXISTING_ID]
    assert probe["test_counts"] == {"passed": 1, "failed": 1, "errored": 0}
    assert "test_failure" not in probe
    log = _evidence_log(context)
    assert PRE_EXISTING_ID in log
    assert "pre-existing on the base and not blocking" in log
    assert "rate 0.5" in log


def test_the_ids_reported_for_a_marked_stage_3_payload_are_a_copy(tmp_path: Path, monkeypatch) -> None:
    repo = _review_repo(tmp_path / "repo")
    _forbid_head_measurement(monkeypatch)
    payload = _marked_stage_3_payload(checked_git(repo, "rev-parse", "HEAD"))
    gate = local_tests._ReviewTestGate(_context(repo, payload), str(repo))

    _tests_failed, probe = _guarded_evidence(gate)
    probe["pre_existing_test_failures"].append(NEW_ID)

    assert payload["test_pre_existing_failures"] == [PRE_EXISTING_ID]
    assert _guarded_evidence(gate)[1]["pre_existing_test_failures"] == [PRE_EXISTING_ID]


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"tests_failed": 2}, id="more-failures-than-marked-ids"),
        pytest.param({"tests_errored": 1}, id="an-error-beside-the-marked-failure"),
        pytest.param({"tests_failed": 0}, id="fewer-failures-than-marked-ids"),
        pytest.param({"test_failure_classification": "introduced"}, id="introduced"),
        pytest.param({"test_failure_classification": "flaky"}, id="flaky"),
        pytest.param({"test_failure_classification": "environment"}, id="environment"),
        pytest.param({"test_failure_classification": None}, id="no-classification"),
        pytest.param({"test_pre_existing_failures": []}, id="no-marked-ids"),
        pytest.param({"test_pre_existing_failures": None}, id="marker-missing"),
        pytest.param({"test_pre_existing_failures": PRE_EXISTING_ID}, id="marker-is-a-string"),
        pytest.param({"test_pre_existing_failures": (PRE_EXISTING_ID,)}, id="marker-is-a-tuple"),
        pytest.param({"test_pre_existing_failures": [""]}, id="empty-id"),
        pytest.param({"test_pre_existing_failures": [7]}, id="non-string-id"),
        pytest.param({"tests_failed": True}, id="boolean-failed-count"),
        pytest.param({"tests_failed": 0, "tests_errored": True}, id="boolean-errored-count"),
        pytest.param({"tests_failed": "1"}, id="string-failed-count"),
        pytest.param({"tests_failed": 1.0}, id="float-failed-count"),
        pytest.param({"tests_errored": None}, id="errored-count-missing"),
        pytest.param({"tests_failed": None}, id="failed-count-missing"),
    ],
)
def test_a_stage_3_payload_that_is_not_marked_pre_existing_only_stays_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
) -> None:
    repo = _review_repo(tmp_path / "repo")
    _forbid_head_measurement(monkeypatch)
    context = _context(repo, _marked_stage_3_payload(checked_git(repo, "rev-parse", "HEAD"), **overrides))
    gate = local_tests._ReviewTestGate(context, str(repo))

    assert gate.stage_3_evidence == (0.5, True)
    tests_failed, probe = _guarded_evidence(gate)

    assert tests_failed is True
    assert _local_tests_check_failed(probe)
    assert probe["test_source"] == "stage_3"
    assert "pre_existing_test_failures" not in probe
    assert "rate 0.5, failed=True" in _evidence_log(context)


def test_a_marked_stage_3_payload_seeds_an_approving_review_loop(tmp_path: Path, monkeypatch) -> None:
    _forbid_head_measurement(monkeypatch)
    context = HARNESS._ctx(tmp_path, _marked_stage_3_payload("stage3-head"))

    result, _github, _sleeps = HARNESS._loop(
        context, dict(HARNESS.LOCAL), gh=None, gh_available=True, ci_registration_timeout=0
    )

    assert result["tests_failed"] is False
    assert result["consensus"]["approved"] is True
    assert result["ci_checks"]["test_source"] == "stage_3"
    assert result["ci_checks"]["pre_existing_test_failures"] == [PRE_EXISTING_ID]
    assert "test_failure" not in result["ci_checks"]


def test_an_unmarked_failing_stage_3_payload_still_ends_the_review_loop_unapproved(tmp_path: Path, monkeypatch) -> None:
    _forbid_head_measurement(monkeypatch)
    unmarked = _marked_stage_3_payload("stage3-head", test_failure_classification="introduced")
    context = HARNESS._ctx(tmp_path, unmarked)

    result, _github, _sleeps = HARNESS._loop(
        context, dict(HARNESS.LOCAL), gh=None, gh_available=True, ci_registration_timeout=0
    )

    assert result["tests_failed"] is True
    assert result["consensus"]["approved"] is False
    assert "pre_existing_test_failures" not in result["ci_checks"]


def test_a_pre_existing_only_head_failure_is_marked_and_not_failed(tmp_path: Path, monkeypatch) -> None:
    repo = _review_repo(tmp_path / "repo")
    head = checked_git(repo, "rev-parse", "HEAD")
    head_run = _HeadRun().install(monkeypatch, tmp_path)
    context = _context(repo)
    gate = local_tests._ReviewTestGate(context, str(repo))

    direct_status: dict[str, Any] = {}
    assert gate.evidence(direct_status) == (0.5, False)
    tests_failed, probe = _guarded_evidence(gate)

    assert tests_failed is False
    assert _local_tests_check_passes(probe)
    assert probe["test_source"] == "review_local"
    assert probe["test_head_sha"] == head
    assert probe["pre_existing_test_failures"] == [PRE_EXISTING_ID]
    assert probe["test_counts"] == {"passed": 1, "failed": 1, "errored": 0}
    assert "test_failure" not in probe
    assert "test_failure" not in direct_status
    assert head_run.measured_repos == [str(repo)]
    assert head_run.diagnosed_repos == [str(repo)]
    log = _evidence_log(context)
    assert PRE_EXISTING_ID in log
    assert "pre-existing on the base and not blocking" in log


def test_a_cleared_head_keeps_its_measured_rate_and_its_blocked_ledger_row(tmp_path: Path, monkeypatch) -> None:
    repo = _review_repo(tmp_path / "repo")
    head = checked_git(repo, "rev-parse", "HEAD")
    head_run = _HeadRun().install(monkeypatch, tmp_path)
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))

    _guarded_evidence(gate)

    cached = gate._tester._cache[head]
    assert (cached.rate, cached.failed, cached.measurement) == (0.5, False, BASE_RED_MEASUREMENT)
    assert gate._tester.pre_existing_failures == {head: (PRE_EXISTING_ID,)}
    loop_outcome = gate._tester.loop_outcomes[head]
    assert (loop_outcome.classification, loop_outcome.status) == ("pre-existing", "blocked")
    rows = head_run.ledger_rows()
    assert [(row["action"], row["classification"], row["outcome"]) for row in rows] == [
        ("test_failure", "pre-existing", "blocked")
    ]
    assert rows[0]["failing_test_ids"] == [PRE_EXISTING_ID]
    assert rows[0]["stage"] == STAGE_4


def test_a_cleared_head_lets_the_review_loop_approve_without_a_local_test_finding(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _review_repo(tmp_path)
    _HeadRun().install(monkeypatch, tmp_path_factory.mktemp("outside-the-review-repo"))
    context = HARNESS._ctx(tmp_path, {"exit_code": 0, "test_pass_rate": None})

    result, _github, _sleeps = HARNESS._loop(
        context, dict(HARNESS.LOCAL), gh=None, gh_available=True, ci_registration_timeout=0
    )

    assert result["tests_failed"] is False
    assert result["consensus"]["approved"] is True
    assert result["ci_checks"]["test_source"] == "review_local"
    assert result["ci_checks"]["pre_existing_test_failures"] == [PRE_EXISTING_ID]
    assert "test_failure" not in result["ci_checks"]


def _assert_head_stays_failed(gate: local_tests._ReviewTestGate, classification: str, failing_ids: list[str]) -> None:
    direct_status: dict[str, Any] = {}
    assert gate.evidence(direct_status) == (0.5, True)
    tests_failed, probe = _guarded_evidence(gate)

    assert tests_failed is True
    assert _local_tests_check_failed(probe)
    assert probe["test_source"] == "review_local"
    assert "pre_existing_test_failures" not in probe
    assert gate._tester.pre_existing_failures == {}
    assert probe["test_failure"]["classification"] == classification
    assert probe["test_failure"]["failing_ids"] == failing_ids
    assert probe["test_failure"]["status"] == "blocked"
    assert "rate 0.5, failed=True" in _evidence_log(gate._context)


def test_a_new_failing_test_still_fails_with_its_test_failure_evidence(tmp_path: Path, monkeypatch) -> None:
    repo = _review_repo(tmp_path / "repo")
    introduced = _failed_rerun([(NEW_ID, "AssertionError: new regression")])
    green_base = RerunResult(passed=True)
    head_run = _HeadRun(_failing_measurement(introduced.output), introduced, green_base).install(monkeypatch, tmp_path)
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))

    _assert_head_stays_failed(gate, "introduced", [NEW_ID])

    assert [(row["classification"], row["outcome"]) for row in head_run.ledger_rows()] == [("introduced", "failure")]


def test_a_new_failure_beside_a_pre_existing_one_still_fails(tmp_path: Path, monkeypatch) -> None:
    repo = _review_repo(tmp_path / "repo")
    both = _failed_rerun([(PRE_EXISTING_ID, BASE_RED_ERROR), (NEW_ID, "AssertionError: new regression")])
    _HeadRun(_failing_measurement(both.output, failed=2), same_env=both).install(monkeypatch, tmp_path)
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))

    _assert_head_stays_failed(gate, "introduced", [PRE_EXISTING_ID, NEW_ID])


def _touch_in_a_commit(repo: Path) -> None:
    (repo / "tests" / "test_base_red.py").write_text("def test_known_red(): assert 1 == 2\n")
    checked_git(repo, "commit", "-q", "-am", "edit the base-red test")


def _touch_in_the_working_tree(repo: Path) -> None:
    (repo / "tests" / "test_base_red.py").write_text("def test_known_red(): assert 1 == 2\n")


@pytest.mark.parametrize("touch", [_touch_in_a_commit, _touch_in_the_working_tree])
def test_a_pre_existing_failure_in_a_test_file_the_change_touches_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, touch: Any
) -> None:
    repo = _review_repo(tmp_path / "repo")
    touch(repo)
    _HeadRun().install(monkeypatch, tmp_path)
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))

    _assert_head_stays_failed(gate, "pre-existing", [PRE_EXISTING_ID])

    _tests_failed, probe = _guarded_evidence(gate)
    assert PRE_EXISTING_ID in probe["test_failure"]["blocked_evidence"]


def test_a_failure_signature_that_differs_from_the_base_still_fails(tmp_path: Path, monkeypatch) -> None:
    repo = _review_repo(tmp_path / "repo")
    different_on_base = _failed_rerun([(PRE_EXISTING_ID, "ValueError: a different defect")])
    _HeadRun(base=different_on_base).install(monkeypatch, tmp_path)
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))

    _assert_head_stays_failed(gate, "pre-existing", [PRE_EXISTING_ID])


def test_a_target_branch_without_a_merge_base_still_fails(tmp_path: Path, monkeypatch) -> None:
    repo = _review_repo(tmp_path / "repo")
    _HeadRun(target_ref="release-that-does-not-exist").install(monkeypatch, tmp_path)
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))

    _assert_head_stays_failed(gate, "pre-existing", [PRE_EXISTING_ID])


def test_the_target_branch_of_the_loop_base_snapshot_decides_the_merge_base(tmp_path: Path, monkeypatch) -> None:
    repo = _review_repo(tmp_path / "repo", target_branch="release")
    _HeadRun(target_ref="release").install(monkeypatch, tmp_path)
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))

    tests_failed, probe = _guarded_evidence(gate)

    assert tests_failed is False
    assert probe["pre_existing_test_failures"] == [PRE_EXISTING_ID]


def test_a_review_directory_that_is_not_a_git_repository_still_fails(tmp_path: Path, monkeypatch) -> None:
    plain_directory = tmp_path / "not-a-repository"
    plain_directory.mkdir()
    _HeadRun().install(monkeypatch, tmp_path)
    gate = local_tests._ReviewTestGate(_context(plain_directory), str(plain_directory))

    tests_failed, probe = _guarded_evidence(gate)

    assert tests_failed is True
    assert _local_tests_check_failed(probe)
    assert "pre_existing_test_failures" not in probe
    assert gate._tester.pre_existing_failures == {}


@pytest.mark.parametrize(
    ("failed", "errored"),
    [pytest.param(2, 0, id="one-failure-unnamed"), pytest.param(1, 1, id="one-error-unnamed")],
)
def test_a_failure_count_above_the_named_ids_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: int, errored: int
) -> None:
    repo = _review_repo(tmp_path / "repo")
    miscounted = _failing_measurement(BASE_RED_RERUN.output, failed=failed, errored=errored)
    _HeadRun(miscounted).install(monkeypatch, tmp_path)
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))

    _assert_head_stays_failed(gate, "pre-existing", [PRE_EXISTING_ID])


def test_a_crashed_failure_loop_still_fails_without_a_marker(tmp_path: Path, monkeypatch) -> None:
    repo = _review_repo(tmp_path / "repo")

    def crash(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("diagnosis broke")

    monkeypatch.setattr(local_tests, "run_measurement", lambda _repo: BASE_RED_MEASUREMENT)
    monkeypatch.setattr(local_tests, "_review_failure_loop", lambda *_: SimpleNamespace(run=crash))
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))

    tests_failed, probe = _guarded_evidence(gate)

    assert tests_failed is True
    assert _local_tests_check_failed(probe)
    assert "pre_existing_test_failures" not in probe
    assert "test_failure" not in probe
    assert gate._tester.pre_existing_failures == {}


def test_a_cleared_head_never_becomes_resolver_evidence(tmp_path: Path, monkeypatch) -> None:
    repo = _review_repo(tmp_path / "repo")
    head = checked_git(repo, "rev-parse", "HEAD")
    _HeadRun().install(monkeypatch, tmp_path)
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))

    gate.accept_resolver_evidence(head, PASSING_CI_REJECTION)

    assert gate._tester._cache[head].failed is False
    assert gate._resolver_heads == set()
    tests_failed, probe = _guarded_evidence(gate)
    assert tests_failed is False
    assert probe["test_source"] == "review_local"
    assert probe["pre_existing_test_failures"] == [PRE_EXISTING_ID]


@pytest.mark.parametrize(
    ("measurement", "accepted"),
    [
        pytest.param(TestMeasurement(1.0, 2, 0, 0, 0, None, ""), True, id="genuinely-passing"),
        pytest.param(TestMeasurement(1.0, 2, 0, 0, 0, "", ""), True, id="genuinely-passing-with-an-empty-error"),
        pytest.param(TestMeasurement(0.5, 1, 1, 0, 1, None, ""), False, id="rate-below-one"),
        pytest.param(TestMeasurement(1.0, 2, 0, 0, 1, None, ""), False, id="non-zero-exit-code"),
        pytest.param(TestMeasurement(0.5, 1, 1, 0, 0, None, ""), False, id="rate-below-one-with-a-zero-exit-code"),
        pytest.param(TestMeasurement(None, None, None, None, 0, None, ""), False, id="unmeasured"),
        pytest.param(TestMeasurement(1.0, 2, 0, 0, 0, "uv was not found on PATH", ""), False, id="run-error"),
    ],
)
def test_resolver_evidence_requires_a_genuinely_passing_run_even_when_not_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, measurement: TestMeasurement, accepted: bool
) -> None:
    repo = _review_repo(tmp_path / "repo")
    head = checked_git(repo, "rev-parse", "HEAD")
    _forbid_head_measurement(monkeypatch)
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))
    gate._tester._cache[head] = _LocalTestOutcome(measurement.rate, False, measurement)

    gate.accept_resolver_evidence(head, PASSING_CI_REJECTION)

    assert (head in gate._resolver_heads) is accepted


def test_a_ledger_only_commit_keeps_the_pre_existing_marker_without_a_new_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _review_repo(tmp_path / "repo")
    code_head = checked_git(repo, "rev-parse", "HEAD")
    head_run = _HeadRun().install(monkeypatch, tmp_path)
    gate = local_tests._ReviewTestGate(_context(repo), str(repo))
    _guarded_evidence(gate)

    checked_git(repo, "commit", "-q", "--allow-empty", "-m", "ledger-only commit")
    ledger_head = checked_git(repo, "rev-parse", "HEAD")
    gate.advance_ledger_head(code_head, ledger_head)
    tests_failed, probe = _guarded_evidence(gate)

    assert tests_failed is False
    assert probe["test_head_sha"] == ledger_head
    assert probe["pre_existing_test_failures"] == [PRE_EXISTING_ID]
    assert "test_failure" not in probe
    assert head_run.measured_repos == [str(repo)]


def test_many_pre_existing_ids_are_all_reported_and_the_log_names_the_first_five() -> None:
    ids = [f"tests/test_base_red.py::test_known_red_{number:02d}" for number in range(7)]

    detail = local_tests._pre_existing_detail(0.3, ids)

    assert all(test_id in detail for test_id in ids[:5])
    assert all(test_id not in detail for test_id in ids[5:])
    assert "7 failure(s) pre-existing on the base and not blocking" in detail
    assert detail.endswith("(+2 more)")
