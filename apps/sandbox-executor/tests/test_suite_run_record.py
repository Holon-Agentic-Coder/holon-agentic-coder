from __future__ import annotations

import ast
import re
import subprocess
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path

import pytest
from sandbox_executor import last_test_run
from sandbox_executor.entrypoint.failed_test_names import run_failing_ids
from sandbox_executor.entrypoint.test_failure_classify import ShortSummaryRunner
from sandbox_executor.entrypoint.test_failure_loop import measure_selection
from sandbox_executor.last_test_run import (
    KIND_BACKGROUND,
    KIND_CONFLICT_RESOLVER,
    KIND_CONSOLIDATED,
    KIND_LOCAL,
    KIND_RESOLVER_PRE_PUSH,
    KIND_STAGE_3,
    KIND_TRIAL,
    FailedTests,
    SuiteRun,
    forget_test_runs,
    last_failed_tests,
    ran_tests,
    record_suite_run,
    suite_run_kind,
)

from tests.process_helpers import checked_git

SOURCE = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"

RECORDER_CHAIN = {
    "record_finished_run": ("entrypoint/test_measurement.py", "record_suite_run"),
    "record_measurement": ("entrypoint/test_measurement.py", "record_finished_run"),
    "_record_tree_run": ("flow/review/head_test_evidence.py", "record_finished_run"),
    "_record_pre_push_run": ("entrypoint/review_loop_verify.py", "record_finished_run"),
    "_run_recorded": ("entrypoint/review_loop_verify.py", "_record_pre_push_run"),
    "_run_pre_push_tests": ("entrypoint/review_loop_verify.py", "_run_recorded"),
    "_timed_tests": ("entrypoint/conflict_resolver_verify.py", "record_finished_run"),
    "run_failing_ids": ("entrypoint/failed_test_names.py", "record_finished_run"),
    "measure_command": ("entrypoint/test_measurement.py", "record_measurement"),
    "run_test_task": ("entrypoint/test_measurement.py", "measure_command"),
    "run_targeted_selection": ("entrypoint/targeted_test_mode.py", "measure_command"),
    "measure_selection": ("entrypoint/test_failure_loop.py", "run_targeted_selection"),
    "_measure_with_short_summary": ("flow/review/local_tests.py", "measure_selection"),
    "run_measurement": ("flow/review/local_tests.py", "_measure_with_short_summary"),
}
RECORDED_RUNNERS = frozenset(RECORDER_CHAIN) - {"run_failing_ids"}
RECORDED_RERUN_MODULES = frozenset({"failed_test_names", "test_failure_loop", "local_tests"})
UNRECORDED_COMMANDS = frozenset(
    {
        "run_command_with_records",
        "run_with_records",
        "rerun_ids_command",
        "resolve_impacted_tests",
        "targeted_impacted_command",
        "FULL_SUITE_COMMAND",
        "RECORD_RERUN_COMMAND",
        "RERUN_COMMAND",
        "TARGETED_COMMAND_PREFIX",
        "TEST_COMMAND",
        "VERIFICATION_GATES",
        "_RERUN_COMMAND",
        "_TEST_COMMAND",
    }
)
COMMAND_TEXT = re.compile(r"(?:uv run )?(?:task test|pytest)\b")

SELF_CHECK = "compares the cases of the change with the plan tip; its result is advice for the agent and halts no flow"
CRITERION_PROOF = "verifies execution-note acceptance-criterion proofs; its result is advisory and halts no flow"
BUILDS_NO_RUN = "only chooses or describes the command; the function that starts it is recorded"
UNRECORDED_SITES = {
    "entrypoint/executor/criterion_proof_runs.py::run_head_proof_tests": CRITERION_PROOF,
    "entrypoint/executor/criterion_proof_runs.py::run_base_proof_tests": CRITERION_PROOF,
    "entrypoint/executor/self_check_base_tests.py::_BaseTestRun.head_failures": SELF_CHECK,
    "entrypoint/executor/self_check_plan_tip.py::PlanTipComparison.still_failing_on_head": SELF_CHECK,
    "entrypoint/executor/self_check_plan_tip.py::PlanTipComparison.collected_ids": "collects tests and runs none",
    "entrypoint/executor/self_check_skipped_cases.py::OutcomeRecordingSession.__call__": SELF_CHECK,
    "entrypoint/executor/self_check_skipped_cases.py::failing_in_tree": SELF_CHECK,
    "entrypoint/executor/self_check_skipped_cases.py::now_skipping": SELF_CHECK,
    "entrypoint/test_failure_classify.py::BaseSnapshot.__call__": "runs the base tree, whose failures halt no flow",
    "entrypoint/test_failure_classify.py::run_failing_ids": "wrapped by the recorded run_failing_ids",
    "entrypoint/conflict_resolver.py::resolve": BUILDS_NO_RUN,
    "entrypoint/executor/targeted.py::executor_turn_env": BUILDS_NO_RUN,
    "entrypoint/conflict_resolver_verify.py::targeted_verification_step": BUILDS_NO_RUN,
    "entrypoint/test_measurement.py::_selected_test_files": BUILDS_NO_RUN,
    "entrypoint/executor/prompt.py::_impacted_test_guidance": BUILDS_NO_RUN,
    "entrypoint/executor/targeted.py::targeted_test_guidance": BUILDS_NO_RUN,
    "entrypoint/review_loop_prompt.py::_impacted_test_prompt_line": BUILDS_NO_RUN,
    "entrypoint/review_loop_prompt.py::_targeted_test_prompt_line": BUILDS_NO_RUN,
    "entrypoint/review_loop_verify.py::_PrePushTests.selected_tests": BUILDS_NO_RUN,
    "entrypoint/review_loop_verify.py::_pre_push_test_command": BUILDS_NO_RUN,
    "entrypoint/review_loop_verify.py::_slot_for": BUILDS_NO_RUN,
    "flow/review/streaming_landing.py::_collect_test_ids": "collects tests and runs none",
}
TRIAL_SITES = frozenset(
    {
        "flow/review/streaming_buildup.py::_complete_failed_ids_for_selection",
        "flow/review/streaming_landing.py::_run_extra_ids",
    }
)


@dataclass(frozen=True)
class SuiteStart:
    site: str
    recorded: bool


def _imported_modules(tree: ast.Module) -> dict[str, str]:
    return {
        alias.asname or alias.name: (node.module or "").rsplit(".", 1)[-1]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }


def _scopes(body: list[ast.stmt], prefix: str = "") -> Iterator[tuple[str, ast.stmt]]:
    for node in body:
        if isinstance(node, ast.ClassDef):
            yield from _scopes(node.body, f"{prefix}{node.name}.")
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield prefix + node.name, node
        elif not isinstance(node, ast.Import | ast.ImportFrom):
            target = node.targets[0] if isinstance(node, ast.Assign) else getattr(node, "target", None)
            yield prefix + (target.id if isinstance(target, ast.Name) else "<module>"), node


def _spells_a_test_command(node: ast.AST) -> bool:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "split":
        texts = [part.value for part in ast.walk(node) if isinstance(part, ast.Constant)]
        return any(isinstance(text, str) and COMMAND_TEXT.match(text) for text in texts)
    if not isinstance(node, ast.Tuple | ast.List):
        return False
    words = [item.value if isinstance(item, ast.Constant) else None for item in node.elts]
    return "pytest" in words or ("task", "test") in pairwise(words)


def _referenced(node: ast.AST, own_module: str, imported: dict[str, str]) -> tuple[str, str]:
    if isinstance(node, ast.Name):
        return node.id, imported.get(node.id, own_module)
    if isinstance(node, ast.Attribute):
        return node.attr, node.value.id if isinstance(node.value, ast.Name) else ""
    return "", ""


def suite_starts(source: str, path: str) -> list[SuiteStart]:
    tree = ast.parse(source)
    imported, own_module = _imported_modules(tree), Path(path).stem
    starts = []
    for scope, statement in _scopes(tree.body):
        if scope in UNRECORDED_COMMANDS:
            continue
        nodes = list(ast.walk(statement))
        references = {_referenced(node, own_module, imported) for node in nodes}
        names = {name for name, _module in references}
        rerun_modules = {module for name, module in references if name == "run_failing_ids"}
        unrecorded_rerun = bool(rerun_modules - RECORDED_RERUN_MODULES)
        recorded = bool(names & RECORDED_RUNNERS)
        unrecorded = unrecorded_rerun or bool(names & UNRECORDED_COMMANDS) or any(map(_spells_a_test_command, nodes))
        if recorded or unrecorded or rerun_modules:
            starts.append(SuiteStart(f"{path}::{scope}", recorded or not unrecorded))
    return starts


@pytest.fixture(scope="module")
def source_starts() -> dict[str, bool]:
    starts: dict[str, bool] = {}
    for file in sorted(SOURCE.rglob("*.py")):
        found = suite_starts(file.read_text(encoding="utf-8"), file.relative_to(SOURCE).as_posix())
        starts.update({start.site: start.recorded for start in found})
    return starts


def test_every_function_that_starts_a_test_command_records_its_run(source_starts) -> None:
    unrecorded = {site for site, recorded in source_starts.items() if not recorded}

    assert sorted(unrecorded - UNRECORDED_SITES.keys()) == [], "record this run or give a reason in UNRECORDED_SITES"
    assert sorted(UNRECORDED_SITES.keys() - unrecorded) == [], "remove these outdated entries of UNRECORDED_SITES"


def test_the_two_trial_sites_start_their_runs_through_the_recorded_rerun(source_starts) -> None:
    assert {site: source_starts.get(site) for site in TRIAL_SITES} == dict.fromkeys(TRIAL_SITES, True)


@pytest.mark.parametrize("name", RECORDER_CHAIN)
def test_every_recorded_runner_still_leads_to_the_recorder(name) -> None:
    path, next_name = RECORDER_CHAIN[name]
    scopes = dict(_scopes(ast.parse((SOURCE / path).read_text(encoding="utf-8")).body))

    assert next_name in {_referenced(node, "", {})[0] for node in ast.walk(scopes[name])}


RAW_IMPORT = "from sandbox_executor.entrypoint.test_failure_classify import run_failing_ids\n"
RECORDED_IMPORT = "from sandbox_executor.entrypoint.failed_test_names import run_failing_ids\n"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('def check(run):\n    run(["uv", "run", "task", "test"])\n', [("check", False)]),
        ('def check(run):\n    run(("uv", "run", "pytest", "-q", *FILES))\n', [("check", False)]),
        ('def check(run):\n    run("uv run pytest tests".split())\n', [("check", False)]),
        ('def check(run):\n    run(shlex.split("uv run task test"))\n', [("check", False)]),
        ('SUITE = ("uv", "run", "task", "test")\n', [("SUITE", False)]),
        ("class Gate:\n    def run(self):\n        start(impacted.FULL_SUITE_COMMAND)\n", [("Gate.run", False)]),
        ("def check(run, env):\n    run_command_with_records(run, env, None)\n", [("check", False)]),
        (RAW_IMPORT + "def check(ids, env):\n    run_failing_ids(ids, env, '.')\n", [("check", False)]),
        ("def check(ids, env):\n    classify.run_failing_ids(ids, env, '.')\n", [("check", False)]),
        (RECORDED_IMPORT + "def check(ids, env):\n    run_failing_ids(ids, env, '.')\n", [("check", True)]),
        ("def check(path):\n    return run_test_task(path)\n", [("check", True)]),
        ("def check(run):\n    record_finished_run(at, run(_TEST_COMMAND), '')\n", [("check", True)]),
        ('def check(run):\n    run(["uv", "run", "task", "lint"])\n', []),
        ('def hint():\n    return "Run `uv run pytest <paths>` before the commit."\n', []),
    ],
)
def test_a_new_call_site_is_found_and_reported_unless_it_is_recorded(source, expected) -> None:
    found = suite_starts(source, "flow/new_gate.py")

    assert [(start.site, start.recorded) for start in found] == [
        (f"flow/new_gate.py::{scope}", recorded) for scope, recorded in expected
    ]


A, B = "tests/test_a.py::test_0", "tests/test_b.py::test_1"


@pytest.fixture(autouse=True)
def no_earlier_test_run() -> Iterator[None]:
    forget_test_runs()
    yield
    forget_test_runs()


@pytest.fixture
def two_checkouts(tmp_path: Path) -> tuple[Path, Path]:
    first, second = tmp_path / "first", tmp_path / "second"
    (first / "tests").mkdir(parents=True)
    for name in ("test_a.py", "test_b.py"):
        (first / "tests" / name).write_text("def test_0():\n    assert True\n")
    checked_git(first, "init", "-q", "-b", "main")
    checked_git(first, "add", "-A")
    checked_git(first, "commit", "-q", "-m", "init")
    checked_git(first, "worktree", "add", "-q", "-b", "other", str(second))
    return first, second


def run_suite(checkout: Path, *failed_ids: str, selected: list[str] | None = None) -> None:
    summary = [f"FAILED {test_id} - AssertionError" for test_id in failed_ids]
    counts = f"{len(failed_ids)} failed, 3 passed in 0.5s" if failed_ids else "3 passed in 0.5s"
    stdout = "\n".join(["=== short test summary info ===", *summary, counts])
    session = ShortSummaryRunner(lambda argv, *_: subprocess.CompletedProcess(argv, bool(failed_ids), stdout, ""))
    measure_selection(str(checkout), session, targeted=([], selected) if selected else None)


def test_the_same_commit_in_another_directory_shares_the_record(two_checkouts) -> None:
    first, second = two_checkouts
    run_suite(first, A)
    run_suite(second, B)
    assert last_failed_tests() == FailedTests((A, B))

    run_suite(second)
    assert last_failed_tests() is None


def test_a_passing_run_of_the_next_commit_in_the_same_directory_clears_nothing(two_checkouts) -> None:
    first, _second = two_checkouts
    run_suite(first, A)
    checked_git(first, "commit", "-q", "--allow-empty", "-m", "next")
    run_suite(first)

    assert last_failed_tests() == FailedTests((A,))


@pytest.mark.parametrize(
    ("selected", "expected"),
    [(["tests/test_b.py"], FailedTests((A,))), (["tests/test_a.py"], None), (None, None)],
)
def test_a_passing_run_clears_the_names_only_when_it_ran_them(two_checkouts, selected, expected) -> None:
    first, _second = two_checkouts
    run_suite(first, A)
    run_suite(first, selected=selected)

    assert last_failed_tests() == expected


def test_two_parallel_runs_of_one_commit_keep_the_names_of_both(two_checkouts) -> None:
    def resolver_pass(checkout: Path, failed_id: str) -> None:
        with suite_run_kind(KIND_RESOLVER_PRE_PUSH):
            run_suite(checkout, failed_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(resolver_pass, two_checkouts, (A, B)))

    failed = last_failed_tests()
    assert failed is not None
    assert sorted(failed.names) == [A, B]


def test_a_rerun_keeps_its_result_when_its_names_cannot_be_recorded(two_checkouts, monkeypatch, caplog) -> None:
    def broken(*_args) -> None:
        raise ValueError("record")

    monkeypatch.setattr(last_test_run, "_kept_after", broken)
    failed = subprocess.CompletedProcess([], 1, f"FAILED {A} - AssertionError\n1 failed in 0.1s", "")

    rerun = run_failing_ids((A,), {}, str(two_checkouts[0]), lambda *_: failed)

    assert rerun.ran and not rerun.passed and rerun.failing_ids == (A,)
    assert f"The tests of a {KIND_LOCAL} run could not be recorded: ValueError: record" in caplog.text
    assert not ran_tests()


ROUND_KINDS = (KIND_CONSOLIDATED, KIND_RESOLVER_PRE_PUSH)
FILE_OF_A, FILE_OF_B = "tests/test_a.py", "tests/test_b.py"
CLASS_OF_B, NESTED_CLASS_OF_B = f"{FILE_OF_B}::TestB", f"{FILE_OF_B}::TestOuter::TestInner"
EARLIER_COMMIT, LATER_COMMIT = "1" * 40, "2" * 40
CONSOLIDATED_FAILED_ON_A = SuiteRun(KIND_CONSOLIDATED, EARLIER_COMMIT, EARLIER_COMMIT, False, (A,), full_suite=True)
RESOLVER_FAILED_ON_A = replace(CONSOLIDATED_FAILED_ON_A, kind=KIND_RESOLVER_PRE_PUSH)


def passing_run(
    kind: str, commit: str, selected: tuple[str, ...] | None = None, iteration: int | None = None
) -> SuiteRun:
    return SuiteRun(
        kind, commit, commit, True, selected_tests=selected or (), full_suite=selected is None, iteration=iteration
    )


def of_the_earlier_commit(base: str, _branch: str) -> bool:
    return base == EARLIER_COMMIT


def of_the_later_commit(base: str, _branch: str) -> bool:
    return base == LATER_COMMIT


@pytest.mark.parametrize("later_kind", ROUND_KINDS)
@pytest.mark.parametrize("earlier_kind", ROUND_KINDS)
def test_a_passing_full_run_of_another_commit_removes_the_earlier_names(earlier_kind, later_kind) -> None:
    record_suite_run(replace(CONSOLIDATED_FAILED_ON_A, kind=earlier_kind, failing_ids=(A, B), iteration=1))
    record_suite_run(passing_run(later_kind, LATER_COMMIT, iteration=2))

    assert last_failed_tests() is None


@pytest.mark.parametrize("later_kind", ROUND_KINDS)
@pytest.mark.parametrize(
    ("failed_ids", "selected", "expected"),
    [
        ((A,), (FILE_OF_A,), None),
        ((A, B), (FILE_OF_A, FILE_OF_B), None),
        ((A,), (A,), None),
        ((A,), (FILE_OF_B,), FailedTests((A,))),
        ((A, B), (FILE_OF_A,), FailedTests((A, B))),
        ((A,), (), FailedTests((A,))),
    ],
    ids=["its_file", "both_files", "its_test", "another_file", "one_of_two_files", "empty_selection"],
)
def test_a_passing_targeted_run_removes_only_a_record_whose_every_test_it_ran(
    later_kind, failed_ids, selected, expected
) -> None:
    record_suite_run(replace(CONSOLIDATED_FAILED_ON_A, failing_ids=failed_ids))
    record_suite_run(passing_run(later_kind, LATER_COMMIT, selected, iteration=2))

    assert last_failed_tests() == expected


@pytest.mark.parametrize("later_kind", ROUND_KINDS)
@pytest.mark.parametrize(
    ("incomplete", "named"),
    [
        (replace(CONSOLIDATED_FAILED_ON_A, failing_ids=()), FailedTests(())),
        (replace(CONSOLIDATED_FAILED_ON_A, omitted=3), FailedTests((A,), 3)),
    ],
    ids=["no_name", "names_left_out"],
)
def test_a_record_with_incomplete_names_goes_only_after_a_full_run(later_kind, incomplete, named) -> None:
    record_suite_run(incomplete)

    record_suite_run(passing_run(later_kind, LATER_COMMIT, (FILE_OF_A,), iteration=2))
    assert last_failed_tests() == named

    record_suite_run(passing_run(later_kind, "3" * 40, iteration=2))
    assert last_failed_tests() is None


@pytest.mark.parametrize("later_kind", ROUND_KINDS)
@pytest.mark.parametrize("earlier_kind", ROUND_KINDS)
def test_a_later_failing_run_with_complete_names_leaves_only_its_own_names(earlier_kind, later_kind) -> None:
    record_suite_run(replace(CONSOLIDATED_FAILED_ON_A, kind=earlier_kind, iteration=1))
    record_suite_run(SuiteRun(later_kind, LATER_COMMIT, LATER_COMMIT, False, (B,), full_suite=True, iteration=2))

    assert last_failed_tests(of_the_earlier_commit) is None
    assert last_failed_tests() == FailedTests((B,))


@pytest.mark.parametrize("later_kind", ROUND_KINDS)
@pytest.mark.parametrize("incomplete", [{}, {"omitted": 2}], ids=["no_name", "names_left_out"])
def test_a_later_failing_run_with_incomplete_names_leaves_both_records(later_kind, incomplete) -> None:
    later_ids = (B,) if incomplete else ()
    record_suite_run(CONSOLIDATED_FAILED_ON_A)
    later = SuiteRun(
        later_kind, LATER_COMMIT, LATER_COMMIT, False, later_ids, full_suite=True, iteration=2, **incomplete
    )
    record_suite_run(later)

    assert last_failed_tests(of_the_earlier_commit) == FailedTests((A,))
    assert last_failed_tests(of_the_later_commit) == FailedTests(later_ids, incomplete.get("omitted", 0))


def test_a_later_failing_targeted_run_keeps_a_record_of_which_it_ran_no_test() -> None:
    record_suite_run(CONSOLIDATED_FAILED_ON_A)
    targeted = SuiteRun(KIND_CONSOLIDATED, LATER_COMMIT, LATER_COMMIT, False, (B,), selected_tests=(FILE_OF_B,))
    record_suite_run(targeted)

    assert last_failed_tests(of_the_earlier_commit) == FailedTests((A,))
    assert last_failed_tests(of_the_later_commit) == FailedTests((B,))


@pytest.mark.parametrize("later_kind", ROUND_KINDS)
@pytest.mark.parametrize(
    ("failed_ids", "selected"),
    [
        ((FILE_OF_B,), None),
        ((FILE_OF_A,), (FILE_OF_A,)),
        ((B, FILE_OF_A), None),
        ((CLASS_OF_B,), None),
        ((NESTED_CLASS_OF_B,), None),
        ((f"{FILE_OF_A}::TestA",), (FILE_OF_A,)),
        ((B, CLASS_OF_B), None),
    ],
    ids=[
        "file_full",
        "file_targeted",
        "file_beside_a_named_test",
        "class_full",
        "nested_class_full",
        "class_targeted",
        "class_beside_a_named_test",
    ],
)
def test_a_later_failing_run_that_names_a_file_or_class_it_could_not_collect_keeps_the_earlier_names(
    later_kind, failed_ids, selected
) -> None:
    record_suite_run(CONSOLIDATED_FAILED_ON_A)
    interrupted = SuiteRun(
        later_kind, LATER_COMMIT, LATER_COMMIT, False, failed_ids, selected or (), selected is None, iteration=2
    )
    record_suite_run(interrupted)

    assert last_failed_tests(of_the_earlier_commit) == FailedTests((A,))
    assert last_failed_tests(of_the_later_commit) == FailedTests(failed_ids)


@pytest.mark.parametrize(
    "failed_id",
    [f"{CLASS_OF_B}::test_1", f"{NESTED_CLASS_OF_B}::test_1", f"{B}[{CLASS_OF_B}]"],
    ids=["method", "method_of_a_nested_class", "parameter_that_names_a_class"],
)
def test_a_later_failing_run_that_names_a_method_or_a_parametrised_test_removes_the_earlier_names(failed_id) -> None:
    record_suite_run(CONSOLIDATED_FAILED_ON_A)
    record_suite_run(SuiteRun(KIND_CONSOLIDATED, LATER_COMMIT, LATER_COMMIT, False, (failed_id,), full_suite=True))

    assert last_failed_tests(of_the_earlier_commit) is None
    assert last_failed_tests() == FailedTests((failed_id,))


@pytest.mark.parametrize(
    ("collector", "error"),
    [
        (FILE_OF_B, "ImportError: No module named 'missing'"),
        (CLASS_OF_B, f"Failed: In {CLASS_OF_B}::test_1: function uses no argument 'missing'"),
        (NESTED_CLASS_OF_B, f"Failed: In {NESTED_CLASS_OF_B}::test_1: function uses no argument 'missing'"),
    ],
    ids=["file", "class", "nested_class"],
)
def test_a_consolidated_run_interrupted_at_collection_keeps_the_names_of_the_round_before(
    two_checkouts, collector, error
) -> None:
    first, second = two_checkouts
    checked_git(second, "commit", "-q", "--allow-empty", "-m", "next round")
    interrupted = "\n".join(
        [
            "=== short test summary info ===",
            f"ERROR {collector} - {error}",
            "!!! Interrupted: 1 error during collection !!!",
            "=== 1 error in 0.5s ===",
        ]
    )

    with suite_run_kind(KIND_CONSOLIDATED):
        run_suite(first, A)
        measure_selection(
            str(second), ShortSummaryRunner(lambda argv, *_: subprocess.CompletedProcess(argv, 2, interrupted, ""))
        )

    assert last_failed_tests() == FailedTests((collector,))
    first_commit = checked_git(first, "rev-parse", "HEAD")
    assert last_failed_tests(lambda base, _branch: base == first_commit) == FailedTests((A,))


@pytest.mark.parametrize("passing_commit", [EARLIER_COMMIT, LATER_COMMIT], ids=["same_commit", "another_commit"])
@pytest.mark.parametrize(
    ("passing_iteration", "expected"),
    [(1, FailedTests((A,))), (2, FailedTests((A,))), (3, None)],
    ids=["lower", "equal", "higher"],
)
def test_only_a_resolver_pass_of_a_higher_iteration_removes_the_names_of_a_failing_pass(
    passing_commit, passing_iteration, expected
) -> None:
    record_suite_run(replace(RESOLVER_FAILED_ON_A, iteration=2))
    record_suite_run(passing_run(KIND_RESOLVER_PRE_PUSH, passing_commit, iteration=passing_iteration))

    assert last_failed_tests() == expected


@pytest.mark.parametrize(
    "failing",
    [
        RESOLVER_FAILED_ON_A,
        replace(RESOLVER_FAILED_ON_A, iteration=1),
        CONSOLIDATED_FAILED_ON_A,
    ],
    ids=["pass_without_an_iteration", "pass_of_an_iteration", "consolidated"],
)
def test_a_resolver_run_without_an_iteration_removes_nothing_of_another_commit(failing) -> None:
    record_suite_run(failing)
    record_suite_run(passing_run(KIND_RESOLVER_PRE_PUSH, LATER_COMMIT))

    assert last_failed_tests() == FailedTests((A,))


@pytest.mark.parametrize("failing_iteration", [None, 1])
def test_a_resolver_run_without_an_iteration_still_clears_its_own_commit(failing_iteration) -> None:
    record_suite_run(replace(RESOLVER_FAILED_ON_A, iteration=failing_iteration))
    record_suite_run(passing_run(KIND_RESOLVER_PRE_PUSH, EARLIER_COMMIT))

    assert last_failed_tests() is None


def test_a_resolver_pass_with_an_iteration_keeps_a_failing_pass_whose_iteration_is_not_known() -> None:
    record_suite_run(RESOLVER_FAILED_ON_A)
    record_suite_run(passing_run(KIND_RESOLVER_PRE_PUSH, LATER_COMMIT, iteration=9))

    assert last_failed_tests() == FailedTests((A,))


@pytest.mark.parametrize("resolver_iteration", [None, 1, 9])
def test_a_consolidated_run_removes_a_resolver_record_of_any_iteration(resolver_iteration) -> None:
    record_suite_run(replace(RESOLVER_FAILED_ON_A, iteration=resolver_iteration))
    record_suite_run(passing_run(KIND_CONSOLIDATED, LATER_COMMIT))

    assert last_failed_tests() is None


@pytest.mark.parametrize(("joined_iteration", "expected"), [(2, None), (None, FailedTests((A, B)))])
def test_a_failing_pass_that_joins_a_record_of_its_commit_leaves_it_the_iteration_of_both(
    joined_iteration, expected
) -> None:
    record_suite_run(replace(RESOLVER_FAILED_ON_A, iteration=1))
    record_suite_run(replace(RESOLVER_FAILED_ON_A, failing_ids=(B,), iteration=joined_iteration))
    assert last_failed_tests() == FailedTests((A, B))

    record_suite_run(passing_run(KIND_RESOLVER_PRE_PUSH, LATER_COMMIT, iteration=2))
    assert last_failed_tests() == FailedTests((A, B))

    record_suite_run(passing_run(KIND_RESOLVER_PRE_PUSH, "3" * 40, iteration=3))
    assert last_failed_tests() == expected


@pytest.mark.parametrize("round_kind", ROUND_KINDS)
@pytest.mark.parametrize("other_kind", [KIND_LOCAL, KIND_STAGE_3, KIND_BACKGROUND, KIND_CONFLICT_RESOLVER, KIND_TRIAL])
def test_a_run_of_the_two_kinds_and_a_record_of_another_kind_leave_each_other_alone(round_kind, other_kind) -> None:
    record_suite_run(replace(CONSOLIDATED_FAILED_ON_A, kind=other_kind, iteration=1))
    record_suite_run(passing_run(round_kind, LATER_COMMIT, iteration=2))
    assert last_failed_tests(of_the_earlier_commit) == (None if other_kind == KIND_TRIAL else FailedTests((A,)))

    forget_test_runs()
    record_suite_run(replace(CONSOLIDATED_FAILED_ON_A, kind=round_kind, iteration=1))
    record_suite_run(passing_run(other_kind, LATER_COMMIT, iteration=2))
    assert last_failed_tests(of_the_earlier_commit) == FailedTests((A,))


@pytest.mark.parametrize("later_kind", ROUND_KINDS)
@pytest.mark.parametrize(
    ("base", "branch"),
    [(EARLIER_COMMIT, ""), ("4" * 40, ""), ("4" * 40, "branch-with-a-ledger-commit")],
    ids=["same_head", "moved_head", "moved_head_of_a_named_branch"],
)
def test_the_branch_head_of_either_run_does_not_decide_what_a_later_run_removes(later_kind, base, branch) -> None:
    record_suite_run(SuiteRun(KIND_CONSOLIDATED, EARLIER_COMMIT, EARLIER_COMMIT, False, (A,), full_suite=True))
    later = SuiteRun(later_kind, LATER_COMMIT, base, True, full_suite=True, branch=branch, iteration=2)
    record_suite_run(later)

    assert last_failed_tests() is None
