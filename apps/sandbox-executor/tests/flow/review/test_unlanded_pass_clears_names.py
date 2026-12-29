from __future__ import annotations

import itertools
import json
import os
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import review_loop_verify
from sandbox_executor.entrypoint.targeted_test_mode import NO_TARGETED_TESTS_REASON, ReviewTestRun
from sandbox_executor.entrypoint.test_failure_classify import ShortSummaryRunner
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS, drained
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow.review import consolidated_verification, resolver_failure_report
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.resolver import ResolverInput, ResolverOutcome, _dispatch_review_resolver
from sandbox_executor.flow.review.streaming_consolidation import _consolidated_tree_verifier
from sandbox_executor.flow.review.streaming_dispatch import _StreamingConfig, _StreamingCoordinator
from sandbox_executor.flow.review.test_run_record import _recording_test_runs
from sandbox_executor.last_test_run import NO_TEST_NAME_FOUND, forget_test_runs
from sandbox_executor.resolver_result import RAN_FULL_SUITE_KEY, RAN_TEST_FILES_KEY, TEST_RUNS_KEY
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.review.test_consolidated_tree_verification import _ci_inputs
from tests.flow.review.test_resolver_failure_report import _FakeGitHubAdapter
from tests.flow.review.test_streaming_buildup_and_collection import _STREAM_BRANCH, _init_real_repo
from tests.flow.review.test_test_run_record import _recorded_runs, _script_resolver_result, _test_run_logs
from tests.flow.test_halt_failed_tests import (
    PASSING_OUTPUT,
    STAGE_3_ID,
    _review_halt_carrying_stage_3_names,
    assert_names_logged_and_saved,
    pytest_output,
    saved_payload,
)
from tests.process_helpers import checked_git
from tests.test_resolver_impacted_tests import _callbacks

FULL, TARGETED = "full", "targeted"
CONSOLIDATED, RESOLVER = "consolidated round", "resolver pass"
DURING_TESTS, DURING_RESOLVER = "while the tests run", "while the resolver runs"
ONE_FILE, TWO_FILE = "tests/test_one.py", "tests/test_two.py"
ONE_ID, TWO_ID = f"{ONE_FILE}::test_one", f"{TWO_FILE}::test_two"
TESTED_MODULES = {ONE_FILE: ("one.py", ONE_ID), TWO_FILE: ("two.py", TWO_ID)}
WORKING, BROKEN, FIXED = "OK = True\n", "OK = False\n", "OK = True\nFIXED = True\n"
FILES = {
    "one.py": WORKING,
    "two.py": WORKING,
    "docs/guide.md": "guide\n",
    ONE_FILE: "import one\n\ndef test_one():\n    assert one.OK\n",
    TWO_FILE: "import two\n\ndef test_two():\n    assert two.OK\n",
}
BREAKS_ONE, BREAKS_TWO, BREAKS_BOTH = {"one.py": BROKEN}, {"two.py": BROKEN}, {"one.py": BROKEN, "two.py": BROKEN}
FIXES_ONE, FIXES_TWO, FIXES_DOCUMENT = {"one.py": FIXED}, {"two.py": FIXED}, {"docs/guide.md": "longer guide\n"}
LEDGER_FILE = "holon-knowledge/notes.md"
BRANCH_REF = f"refs/heads/{_STREAM_BRANCH}"
FULL_SUITE_COMMAND = ["uv", "run", "task", "test"]
LINT_COMMAND = ["uv", "run", "task", "lint"]
QUIET_CI = {"source": "github_cli", "total": 0, "passed": 0, "failed": 0, "pending": 0, "checks": []}
RAN_ENTRY = {FULL: {RAN_FULL_SUITE_KEY: True}, TARGETED: {RAN_TEST_FILES_KEY: [ONE_FILE]}}


@dataclass
class TreeTestProcess:
    before_next_tests: list[Callable[[], object]] = field(default_factory=list)
    test_commands: list[list[str]] = field(default_factory=list)

    def __call__(
        self, argv: Sequence[str], cwd: str, timeout: float = 0.0, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        command = list(argv)
        if command == LINT_COMMAND:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        ran = sorted(TESTED_MODULES) if command == FULL_SUITE_COMMAND else sorted(set(command) & set(TESTED_MODULES))
        assert ran, f"a command that runs no test of the repository reached the test process: {command}"
        self.test_commands.append(command)
        while self.before_next_tests:
            self.before_next_tests.pop()()
        modules = [TESTED_MODULES[test_file] for test_file in ran]
        failed = [test_id for module, test_id in modules if (Path(cwd) / module).read_text(encoding="utf-8") == BROKEN]
        output = pytest_output(*failed) if failed else PASSING_OUTPUT
        return subprocess.CompletedProcess(command, 1 if failed else 0, stdout=output, stderr="")


@dataclass
class Review:
    repo: Path
    root: Path
    tests: TreeTestProcess
    monkeypatch: pytest.MonkeyPatch
    push_waits: list[float]
    numbers: Iterator[int] = field(default_factory=itertools.count)

    def context(self, mode: str = FULL) -> FlowContext:
        return FlowContext(
            repo_dir=str(self.repo),
            target_worktree=str(self.repo),
            execution_branch=_STREAM_BRANCH,
            intent_data={"slug": "halt", "target_branch": "main"},
            token_reduce=False,
            targeted_review_tests=mode == TARGETED,
        )

    def target(self) -> ReviewTarget:
        head = checked_git(self.repo, "rev-parse", BRANCH_REF)
        return ReviewTarget(raw=_STREAM_BRANCH, head_branch=_STREAM_BRANCH, head_sha=head, base_branch="main")

    def resolver_tree(self) -> Path:
        tree = self.root / f"resolver-{next(self.numbers)}"
        checked_git(self.repo, "worktree", "add", "-q", "--detach", str(tree), _STREAM_BRANCH)
        return tree

    def ledger_commit(self) -> str:
        notes = self.repo / LEDGER_FILE
        earlier = notes.read_text(encoding="utf-8") if notes.exists() else ""
        return _commit(self.repo, {LEDGER_FILE: f"{earlier}note\n"}, "ledger")

    def move_the_remote_branch(self) -> None:
        origin = self.root / "origin.git"
        checked_git(self.root, "init", "-q", "--bare", str(origin))
        checked_git(self.repo, "remote", "add", "origin", str(origin))
        checked_git(self.repo, "push", "-q", "origin", _STREAM_BRANCH)
        head = checked_git(self.repo, "rev-parse", BRANCH_REF)
        moved = checked_git(
            origin, "commit-tree", f"{head}^{{tree}}", "-p", head, "-m", "moved", env=_review_git_env(os.environ)
        )
        checked_git(origin, "update-ref", BRANCH_REF, moved)


def _commit(tree: Path, edits: Mapping[str, str], message: str = "resolver fix") -> str:
    for rel, content in edits.items():
        path = tree / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    checked_git(tree, "add", "--", *edits)
    checked_git(tree, "commit", "-q", "-m", message, env=_review_git_env(os.environ))
    return checked_git(tree, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def no_earlier_test_run() -> Iterator[None]:
    forget_test_runs()
    RESOLVER_PRE_PUSH_RUNS.clear()
    yield
    forget_test_runs()
    RESOLVER_PRE_PUSH_RUNS.clear()


@pytest.fixture
def review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_push_waits: list[float]) -> Review:
    repo, _base = _init_real_repo(tmp_path, monkeypatch, FILES, with_venv=False)
    tests = TreeTestProcess()
    monkeypatch.setattr(ShortSummaryRunner.__init__, "__defaults__", (tests,))
    monkeypatch.setattr(consolidated_verification, "_runner", tests)
    return Review(repo, tmp_path, tests, monkeypatch, host_push_waits)


def _run_round(
    review: Review, iteration: int, mode: str, edits: Mapping[str, str], *, ledger_commit: str = ""
) -> tuple[ResolverOutcome, _StreamingCoordinator]:
    def resolve(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        if ledger_commit == DURING_RESOLVER:
            review.ledger_commit()
        sha = _commit(Path(worktree), {row.path: edits[row.path]}, f"fix {row.id}")
        applied = FindingDisposition(
            row.id, row.severity, row.path, row.line, row.summary, disposition="applied", commit_sha=sha
        )
        return ResolverOutcome(dispositions=(applied,), head_sha=sha)

    if ledger_commit == DURING_TESTS:
        review.tests.before_next_tests.append(review.ledger_commit)
    context = review.context(mode)
    findings = [
        FindingRow(f"F{number}", "important", rel, 1, (), f"fix {rel}", f"update {rel}")
        for number, rel in enumerate(edits, 1)
    ]
    config = _StreamingConfig(
        context=context,
        target=review.target(),
        iteration=iteration,
        ci_inputs=replace(_ci_inputs(lambda: dict(QUIET_CI)), repo_dir=str(review.repo), review_target=_STREAM_BRANCH),
        run_resolver_fn=resolve,
        verify_fn=_consolidated_tree_verifier(context, findings),
        review_target=_STREAM_BRANCH,
    )
    coordinator = _StreamingCoordinator(config)
    outcome, *_rest = coordinator.run({"source": "github_cli", "checks": []}, findings)
    assert review.tests.before_next_tests == []
    return outcome, coordinator


def _dispatch(
    review: Review, iteration: int, reported: Mapping[str, Any], context: FlowContext | None = None
) -> ResolverOutcome:
    _script_resolver_result(review.root, review.monkeypatch, {"iteration": iteration, **reported})
    return _dispatch_review_resolver(
        context or review.context(), review.target(), iteration, ResolverInput(findings=[])
    )


def _halt(review: Review, result: StageResult | None = None) -> dict[str, Any]:
    halted = result or StageResult(FlowStage.REVIEW, StageStatus.HALTED_FOR_HUMAN, error="fixes not consolidated")
    checkpoint = review.root / f"checkpoint-{next(review.numbers)}.json"
    context = review.context()
    PipelineEngine(context, checkpoint_path=str(checkpoint))._record_stage(halted.stage, halted)
    return {"logs": context.logs, "checkpoint": json.loads(checkpoint.read_text(encoding="utf-8"))}


def _failing_result(head: str, *failed_tests: str) -> dict[str, Any]:
    return {
        "head_sha": head,
        "tests_passed": False,
        "failed_tests": list(failed_tests),
        "error": "Resolver pre-push test failed",
        "test_mode": TARGETED,
        "test_seconds": 1.5,
    }


def _passing_result(head: str, mode: str, **reported: Any) -> dict[str, Any]:
    return {"head_sha": head, "test_mode": mode, "test_seconds": 90.5, TEST_RUNS_KEY: [RAN_ENTRY[mode]], **reported}


def _fail_on_test_one(review: Review, earlier: str, mode: str) -> None:
    if earlier == CONSOLIDATED:
        _run_round(review, 1, mode, BREAKS_ONE)
    else:
        _dispatch(review, 1, _failing_result(_commit(review.resolver_tree(), BREAKS_ONE), ONE_ID))
    assert_names_logged_and_saved(_halt(review), FlowStage.REVIEW, (ONE_ID,))


def _assert_no_test_named(recorded: dict[str, Any]) -> None:
    log = "\n".join(recorded["logs"])
    assert "halted: failed tests" not in log and NO_TEST_NAME_FOUND not in log
    assert "failed_tests" not in saved_payload(recorded, FlowStage.REVIEW)


def _assert_git_refused_the_fix(
    review: Review, outcome: ResolverOutcome, coordinator: _StreamingCoordinator, first_base: str
) -> None:
    assert outcome.pushed is False
    assert [drop.reason for drop in coordinator.dropped_patches] == ["branch_ahead"]
    changed_on_the_branch = checked_git(review.repo, "diff", "--name-only", first_base, _STREAM_BRANCH).splitlines()
    assert changed_on_the_branch == [LEDGER_FILE]


def _assert_the_remote_refused_the_push(review: Review, outcome: ResolverOutcome) -> None:
    assert outcome.pushed is False
    assert "Resolver push failed" in (outcome.error or "") and "[rejected]" in (outcome.error or "")
    # why: a rejection for a moved branch is final, so the push step waits for no second attempt.
    assert review.push_waits == []
    assert checked_git(review.repo, "diff", "--name-only", "main", _STREAM_BRANCH) == ""


@pytest.mark.parametrize("mode", [FULL, TARGETED])
def test_a_passing_round_whose_fix_git_refused_clears_the_names_of_the_round_before(review: Review, mode: str) -> None:
    first_base = checked_git(review.repo, "rev-parse", BRANCH_REF)
    failing, _coordinator = _run_round(review, 1, mode, BREAKS_ONE)
    assert failing.pushed is False and checked_git(review.repo, "rev-parse", BRANCH_REF) == first_base
    assert_names_logged_and_saved(_halt(review), FlowStage.REVIEW, (ONE_ID,))

    passing, coordinator = _run_round(review, 2, mode, FIXES_ONE, ledger_commit=DURING_TESTS)

    _assert_git_refused_the_fix(review, passing, coordinator, first_base)
    _assert_no_test_named(_halt(review))


@pytest.mark.parametrize("mode", [FULL, TARGETED])
def test_a_ledger_commit_between_the_rounds_leaves_the_later_passing_round_clearing_the_names(
    review: Review, mode: str
) -> None:
    first_base = checked_git(review.repo, "rev-parse", BRANCH_REF)
    _run_round(review, 1, mode, BREAKS_ONE)
    second_base = review.ledger_commit()
    assert_names_logged_and_saved(_halt(review), FlowStage.REVIEW, (ONE_ID,))

    passing, coordinator = _run_round(review, 2, mode, FIXES_ONE, ledger_commit=DURING_TESTS)

    assert second_base != first_base and checked_git(review.repo, "rev-parse", BRANCH_REF) != second_base
    _assert_git_refused_the_fix(review, passing, coordinator, first_base)
    _assert_no_test_named(_halt(review))


@pytest.mark.parametrize("mode", [FULL, TARGETED])
@pytest.mark.parametrize("earlier", [CONSOLIDATED, RESOLVER])
def test_a_passing_resolver_pass_whose_push_the_remote_refused_clears_the_earlier_names(
    review: Review, mode: str, earlier: str
) -> None:
    _fail_on_test_one(review, earlier, mode)
    review.move_the_remote_branch()

    outcome = _dispatch(review, 2, _passing_result(_commit(review.resolver_tree(), FIXES_ONE), mode))

    _assert_the_remote_refused_the_push(review, outcome)
    _assert_no_test_named(_halt(review))


def test_a_refused_passing_pass_leaves_one_recorded_run_one_log_line_and_no_failure_comment(
    review: Review, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _FakeGitHubAdapter()
    monkeypatch.setattr(resolver_failure_report, "GitHubAdapter", lambda _worktree: adapter)
    _fail_on_test_one(review, RESOLVER, FULL)
    review.move_the_remote_branch()
    context = review.context()
    rt = SimpleNamespace(
        context=context,
        exec_file=str(review.root / "executions.jsonl"),
        review_target=_STREAM_BRANCH,
        effective_dry_run=False,
    )

    with _recording_test_runs(rt, 2):
        outcome = _dispatch(review, 2, _passing_result(_commit(review.resolver_tree(), FIXES_ONE), FULL), context)

    _assert_the_remote_refused_the_push(review, outcome)
    assert _recorded_runs(rt) == [("resolver_pre_push", FULL, 90.5, 2)]
    assert len(_test_run_logs(context)) == 1
    assert adapter.calls == []
    _assert_no_test_named(_halt(review))


def test_the_entry_of_a_container_verification_clears_the_names_through_the_host(review: Review) -> None:
    def container_command(args: list[str], cwd: str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "git":
            return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)
        return review.tests(args, cwd)

    tree = review.resolver_tree()
    (tree / "one.py").write_text(FIXED, encoding="utf-8")
    verified = review_loop_verify._verify_tests(
        str(tree), 2, callbacks=_callbacks(container_command), test_run=ReviewTestRun(targeted=True)
    )
    reported = drained(RESOLVER_PRE_PUSH_RUNS)
    # why: the container records its own run in its own process, so the host must not see that record.
    forget_test_runs()
    _fail_on_test_one(review, CONSOLIDATED, TARGETED)
    review.move_the_remote_branch()

    outcome = _dispatch(review, 2, _passing_result(_commit(tree, FIXES_ONE, "fix"), TARGETED, test_runs=reported))

    assert verified == (True, True, None)
    assert reported == [RAN_ENTRY[TARGETED]]
    _assert_the_remote_refused_the_push(review, outcome)
    _assert_no_test_named(_halt(review))


@pytest.mark.parametrize("earlier", [CONSOLIDATED, RESOLVER])
def test_a_last_round_that_fails_on_another_test_names_only_its_own_test(review: Review, earlier: str) -> None:
    _fail_on_test_one(review, earlier, FULL)

    failing, _coordinator = _run_round(review, 2, FULL, BREAKS_TWO)

    assert failing.pushed is False
    assert review.tests.test_commands[-1] == FULL_SUITE_COMMAND
    assert_names_logged_and_saved(_halt(review), FlowStage.REVIEW, (TWO_ID,))


@pytest.mark.parametrize(
    ("first_mode", "breaking", "fixing", "named"),
    [
        pytest.param(TARGETED, BREAKS_ONE, FIXES_TWO, (ONE_ID,), id="another-file"),
        pytest.param(FULL, BREAKS_BOTH, FIXES_ONE, (ONE_ID, TWO_ID), id="one-of-two-files"),
    ],
)
def test_a_passing_targeted_round_that_did_not_run_every_named_test_leaves_the_names_whole(
    review: Review, first_mode: str, breaking: Mapping[str, str], fixing: Mapping[str, str], named: tuple[str, ...]
) -> None:
    first_base = checked_git(review.repo, "rev-parse", BRANCH_REF)
    _run_round(review, 1, first_mode, breaking)
    assert_names_logged_and_saved(_halt(review), FlowStage.REVIEW, named)

    passing, coordinator = _run_round(review, 2, TARGETED, fixing, ledger_commit=DURING_TESTS)

    _assert_git_refused_the_fix(review, passing, coordinator, first_base)
    tests_of_the_fixed_module = {test_file for test_file, (module, _id) in TESTED_MODULES.items() if module in fixing}
    assert set(review.tests.test_commands[-1]) & set(TESTED_MODULES) == tests_of_the_fixed_module
    assert_names_logged_and_saved(_halt(review), FlowStage.REVIEW, named)


def test_a_targeted_round_that_selected_no_test_clears_nothing(review: Review) -> None:
    first_base = checked_git(review.repo, "rev-parse", BRANCH_REF)
    _fail_on_test_one(review, CONSOLIDATED, TARGETED)
    commands_of_the_first_round = list(review.tests.test_commands)

    passing, coordinator = _run_round(review, 2, TARGETED, FIXES_DOCUMENT, ledger_commit=DURING_RESOLVER)

    _assert_git_refused_the_fix(review, passing, coordinator, first_base)
    assert review.tests.test_commands == commands_of_the_first_round
    assert_names_logged_and_saved(_halt(review), FlowStage.REVIEW, (ONE_ID,))


@pytest.mark.parametrize("same_commit", [True, False])
def test_a_passing_pass_beside_a_failing_pass_of_its_iteration_clears_nothing(
    review: Review, same_commit: bool
) -> None:
    review.move_the_remote_branch()
    rejected = _commit(review.resolver_tree(), BREAKS_ONE)
    passed = rejected if same_commit else _commit(review.resolver_tree(), FIXES_ONE)
    _dispatch(review, 1, _failing_result(rejected, ONE_ID))

    outcome = _dispatch(review, 1, _passing_result(passed, FULL))

    _assert_the_remote_refused_the_push(review, outcome)
    assert_names_logged_and_saved(_halt(review), FlowStage.REVIEW, (ONE_ID,))


@pytest.mark.parametrize(
    ("mode", "reported"),
    [
        pytest.param(FULL, {TEST_RUNS_KEY: []}, id="full-without-the-entry"),
        pytest.param(TARGETED, {TEST_RUNS_KEY: []}, id="targeted-without-the-entry"),
        pytest.param(TARGETED, {TEST_RUNS_KEY: [{RAN_TEST_FILES_KEY: ONE_FILE}]}, id="files-not-a-list"),
        pytest.param(FULL, {TEST_RUNS_KEY: [{RAN_FULL_SUITE_KEY: "yes"}]}, id="full-suite-not-true"),
        pytest.param(FULL, {TEST_RUNS_KEY: [{**RAN_ENTRY[FULL], "source": "flaky_rerun"}]}, id="entry-of-a-run"),
        pytest.param(TARGETED, {"test_run_error": NO_TARGETED_TESTS_REASON, "test_seconds": 0.0}, id="not-measured"),
    ],
)
def test_a_passing_pass_that_does_not_report_the_tests_it_ran_clears_nothing(
    review: Review, mode: str, reported: Mapping[str, Any]
) -> None:
    _fail_on_test_one(review, RESOLVER, mode)
    review.move_the_remote_branch()

    outcome = _dispatch(review, 2, _passing_result(_commit(review.resolver_tree(), FIXES_ONE), mode, **reported))

    _assert_the_remote_refused_the_push(review, outcome)
    assert_names_logged_and_saved(_halt(review), FlowStage.REVIEW, (ONE_ID,))


def test_a_targeted_pass_as_the_only_run_of_the_stage_leaves_the_stage_3_names(review: Review) -> None:
    review.move_the_remote_branch()

    outcome = _dispatch(review, 1, _passing_result(_commit(review.resolver_tree(), FIXES_ONE), TARGETED))

    _assert_the_remote_refused_the_push(review, outcome)
    recorded = _halt(review, _review_halt_carrying_stage_3_names())
    assert_names_logged_and_saved(recorded, FlowStage.REVIEW, (STAGE_3_ID,))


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
