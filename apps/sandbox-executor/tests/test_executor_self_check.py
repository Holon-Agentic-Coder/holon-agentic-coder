from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sandbox_executor.git as executor_git
from sandbox_executor.entrypoint.conflict_resolver_verify import Verdict
from sandbox_executor.entrypoint.executor import outcome as executor_outcome
from sandbox_executor.entrypoint.executor import self_check
from sandbox_executor.entrypoint.executor import self_check_base_tests as base_tests
from sandbox_executor.entrypoint.executor import self_check_constraint_wording as constraint_wording
from sandbox_executor.entrypoint.executor import self_check_constructs as constructs
from sandbox_executor.entrypoint.executor import self_check_plan_tip as plan_tip_check
from sandbox_executor.entrypoint.executor import self_check_python_constructs as python_constructs
from sandbox_executor.entrypoint.executor import self_check_skipped_cases as skipped_cases
from sandbox_executor.entrypoint.executor import self_check_test_reach as test_reach
from sandbox_executor.entrypoint.executor import self_check_test_runs as test_runs_module
from sandbox_executor.entrypoint.test_failure_classify import RerunResult, rerun_ids_command
from sandbox_executor.entrypoint.test_measurement import run_in_process_group
from sandbox_executor.entrypoint.uv_lock import FROZEN_ENV_NAME, LOCK_FILE
from sandbox_executor.resolver_result import TEST_RUNS_KEY

from tests.executor_fixtures import PlanTipRepo, PlanTipRunFake, RepairTurnFake, SessionFake, _git_without_command_trace

SOURCE_FILE = "src/rules.py"
LEGACY_SOURCE_FILE = "src/legacy.py"
TEST_FILE = "tests/test_rules.py"
FLOW_BRANCH = "flow-branch"
SLEEPING_TOKEN = next(token for token in constructs.FORBIDDEN_TOKENS if token.token_class == constructs.SLEEPING_CALL)
BASE_SOURCE = "def accepts(rule):\n    return bool(rule)\n"
TEST_FIXTURES_FILE = "tests/conftest.py"
SOURCE_MODULE_NAMED_AS_A_TEST = "src/pkg/test_measurement.py"
SOURCE_MODULES_NAMED_AS_TESTS = (
    "src/pkg/test_evidence.py",
    "src/pkg/test_failure_loop.py",
    SOURCE_MODULE_NAMED_AS_A_TEST,
)
COLOCATED_TEST_FILE = "src/rules_test.py"
COLOCATED_BASE_COPY_FILE = "src/base_copy_rules_test_verdicts.py"
ADDED_COLOCATED_TEST_FILE = "src/limits_test.py"
BASE_COPY_FILE = "tests/base_copy_test_rules_verdicts.py"
BASE_SOURCE_RULE = "return bool(rule)"
BASE_TEST_ASSERTION = "assert accepts(named_rule)"
BASE_TEST = (
    "from src.rules import accepts\n\n\n"
    f"def test_accepts_a_named_rule(named_rule):\n    {BASE_TEST_ASSERTION}\n\n\n"
    "def test_refuses_an_empty_rule():\n    assert not accepts('')\n"
)
TEST_FIXTURES = "import pytest\n\n\n@pytest.fixture\ndef named_rule():\n    return 'named'\n"
CHANGED_BASE_CASE = f"{TEST_FILE}::test_accepts_a_named_rule"
WORKTREE_STATUS = ["status", "--porcelain", "--untracked-files=all"]
GAPS_TEST_FILE = str(Path(__file__).with_name("test_executor_self_check_gaps.py"))
CONSTRUCT_MISSES_TEST_FILE = str(Path(__file__).with_name("test_executor_self_check_constructs_misses.py"))
VERDICT_MISSES_TEST_FILE = str(Path(__file__).with_name("test_executor_self_check_verdict_misses.py"))
TEST_RUNS_TEST_FILE = str(Path(__file__).with_name("test_executor_self_check_test_runs.py"))
SELF_CHECK_FIELDS = ["self_check_hits_found", "self_check_hits_remaining", "self_check_seconds", "self_check_errors"]
SELF_CHECK_FIELDS_WITH_BASE_TEST_RUNS = [*SELF_CHECK_FIELDS, TEST_RUNS_KEY]
BASE_TEST_RUN_LINE_PREFIX = "Test run: source self_check_base_test, test_mode=targeted, test_seconds="
PLAN_TIP_FILES = {
    SOURCE_FILE: BASE_SOURCE,
    LEGACY_SOURCE_FILE: f"import time\n\n\ndef wait():\n    {SLEEPING_TOKEN.sample}\n",
    TEST_FILE: BASE_TEST,
    TEST_FIXTURES_FILE: TEST_FIXTURES,
}
REQUIRED_TOKEN_CLASSES = {
    constructs.ENVIRONMENT_READ,
    constructs.BROAD_HANDLER,
    constructs.SHELL_EXECUTION,
    constructs.SUPPRESSION_MARKER,
    constructs.SLEEPING_CALL,
}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PlanTipRepo:
    monkeypatch.setattr(self_check, "_entrypoint_git_runner", _git_without_command_trace)
    monkeypatch.setattr(base_tests, "run_in_process_group", SessionFake())
    monkeypatch.setattr(plan_tip_check, "BaseSnapshot", PlanTipRunFake(RerunResult(passed=True)).snapshot)
    return PlanTipRepo(tmp_path, PLAN_TIP_FILES, FLOW_BRANCH)


@pytest.fixture
def repair_turn(monkeypatch: pytest.MonkeyPatch) -> RepairTurnFake:
    turn = RepairTurnFake()
    monkeypatch.setattr(self_check, "run_agent_turn", turn)
    return turn


def _change_the_rule_and_its_test(repo: PlanTipRepo) -> list[str]:
    repo.replace(SOURCE_FILE, BASE_SOURCE_RULE, "return rule == 'strict'")
    repo.replace(TEST_FILE, BASE_TEST_ASSERTION, "assert accepts('strict')")
    return [SOURCE_FILE, TEST_FILE]


def _without_base_test_run_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if not line.startswith(BASE_TEST_RUN_LINE_PREFIX)]


def _assert_each_base_test_run_printed_once(out: str, test_runs: list[dict[str, Any]]) -> None:
    printed = [line for line in out.splitlines() if line.startswith(BASE_TEST_RUN_LINE_PREFIX)]
    assert len(printed) == len(test_runs)


def _hit_counts(fields: dict[str, Any]) -> tuple[int, int]:
    return fields[self_check.HITS_FOUND_FIELD], fields[self_check.HITS_REMAINING_FIELD]


def _naming(token: constructs.ForbiddenToken) -> list[str]:
    return ["Edit only files in scope.", f"Never add `{token.literal}` to the code."]


@pytest.mark.parametrize("token", constructs.FORBIDDEN_TOKENS, ids=lambda token: token.literal.replace(" ", "_"))
def test_named_forbidden_token_in_an_added_line_is_reported_with_file_and_line(
    repo: PlanTipRepo, token: constructs.ForbiddenToken
) -> None:
    line_number = repo.append(SOURCE_FILE, f"{token.sample}\n")

    findings = self_check.collect_findings(repo.execution(constraints=_naming(token)))

    location, detail = f"{SOURCE_FILE}:{line_number}", f"{token.token_class} `{token.literal}`"
    assert findings.hits == (self_check.SelfCheckHit(self_check.FORBIDDEN_CONSTRUCT_CHECK, location, detail),)


def _token_named_by_no_constraint(repo: PlanTipRepo) -> list[str]:
    repo.append(SOURCE_FILE, f"{SLEEPING_TOKEN.sample}\n")
    return _naming(constructs.FORBIDDEN_TOKENS[0])


def _token_only_in_a_removed_line(repo: PlanTipRepo) -> list[str]:
    repo.write(LEGACY_SOURCE_FILE, "def wait():\n    return None\n")
    return _naming(SLEEPING_TOKEN)


def _token_in_a_file_that_is_not_code(repo: PlanTipRepo) -> list[str]:
    repo.write("docs/notes.txt", f"{SLEEPING_TOKEN.sample}\n")
    repo.write("docs/guide.md", f"{SLEEPING_TOKEN.sample}\n")
    return _naming(SLEEPING_TOKEN)


def _prose_that_describes_the_class_without_its_literal(repo: PlanTipRepo) -> list[str]:
    repo.append(SOURCE_FILE, f"{SLEEPING_TOKEN.sample}\n")
    return ["No sleeping calls, no broad exception handler and no direct environment reads."]


@pytest.mark.parametrize(
    "arrange",
    [
        _token_named_by_no_constraint,
        _token_only_in_a_removed_line,
        _token_in_a_file_that_is_not_code,
    ],
)
def test_token_not_named_or_not_in_an_added_line_is_not_reported(
    repo: PlanTipRepo, arrange: Callable[[PlanTipRepo], list[str]]
) -> None:
    constraints = arrange(repo)

    assert self_check.collect_findings(repo.execution(constraints=constraints)).hits == ()


def test_prose_that_describes_the_class_without_its_literal_is_reported(repo: PlanTipRepo) -> None:
    constraints = _prose_that_describes_the_class_without_its_literal(repo)

    hits = self_check.collect_findings(repo.execution(constraints=constraints)).hits

    assert [hit.detail for hit in hits] == [f"{SLEEPING_TOKEN.token_class} `{SLEEPING_TOKEN.literal}`"]


def test_token_named_outside_the_constraints_is_not_reported(repo: PlanTipRepo) -> None:
    repo.append(SOURCE_FILE, f"{SLEEPING_TOKEN.sample}\n")
    intent = {"goal": f"Replace `{SLEEPING_TOKEN.literal}` in the poller.", "constraints": ["Edit only scope files."]}

    assert self_check.collect_findings(repo.execution(**intent)).hits == ()


def test_the_token_table_covers_the_five_required_classes() -> None:
    assert {token.token_class for token in constructs.FORBIDDEN_TOKENS} == REQUIRED_TOKEN_CLASSES


def test_every_token_sample_holds_its_literal_and_no_literal_twice() -> None:
    literals = [token.literal for token in constructs.FORBIDDEN_TOKENS]

    assert all(token.literal in token.sample for token in constructs.FORBIDDEN_TOKENS)
    assert len(set(literals)) == len(literals)


@pytest.mark.parametrize(
    "module_file",
    [
        *(self_check.__file__, base_tests.__file__, constructs.__file__, plan_tip_check.__file__),
        *(constraint_wording.__file__, python_constructs.__file__),
        *(skipped_cases.__file__, test_reach.__file__, test_runs_module.__file__),
        *(__file__, GAPS_TEST_FILE, CONSTRUCT_MISSES_TEST_FILE, VERDICT_MISSES_TEST_FILE, TEST_RUNS_TEST_FILE),
    ],
)
def test_no_line_of_the_self_check_or_its_test_holds_a_listed_token(module_file: str) -> None:
    lines = Path(module_file).read_text(encoding="utf-8").splitlines()

    assert [
        (number, token.literal)
        for number, line in enumerate(lines, start=1)
        for token in constructs.FORBIDDEN_TOKENS
        if token.literal in line
    ] == []


def test_untracked_code_file_counts_as_added_lines(repo: PlanTipRepo) -> None:
    repo.write("src/poller.py", f"import time\n\n\x0c\ndef poll():\n    {SLEEPING_TOKEN.sample}\n")

    findings = self_check.collect_findings(repo.execution(constraints=_naming(SLEEPING_TOKEN)))

    assert [hit.location for hit in findings.hits] == ["src/poller.py:5"]


def test_added_line_path_and_number_ignore_the_repository_diff_configuration(repo: PlanTipRepo) -> None:
    repo.configure({"diff.mnemonicPrefix": "true", "diff.interHunkContext": "3"})
    repo.write(SOURCE_FILE, f"{SLEEPING_TOKEN.sample}\n{BASE_SOURCE}{SLEEPING_TOKEN.sample}\n")

    findings = self_check.collect_findings(repo.execution(constraints=_naming(SLEEPING_TOKEN)))

    assert [hit.location for hit in findings.hits] == [f"{SOURCE_FILE}:1", f"{SOURCE_FILE}:4"]


def test_added_lines_of_a_diff_carry_the_new_file_line_numbers() -> None:
    diff_text = (
        "diff --git a/src/rules.py b/src/rules.py\nindex 1..2 100644\n--- a/src/rules.py\n+++ b/src/rules.py\n"
        "@@ -1 +1,2 @@\n-old\n+first\x0cpage\n+second\n@@ -7,0 +9 @@ def later():\n+third\n"
        "diff --git a/src/gone.py b/src/gone.py\ndeleted file mode 100644\n--- a/src/gone.py\n+++ /dev/null\n"
        "@@ -1 +0,0 @@\n-removed\n"
    )

    assert list(self_check.added_lines_of_diff(diff_text)) == [
        ("src/rules.py", 1, "first\x0cpage"),
        ("src/rules.py", 2, "second"),
        ("src/rules.py", 9, "third"),
    ]


@pytest.mark.parametrize(
    ("goal", "reported_name"),
    [
        ("Add `test_refuses_a_blank_rule` for the new rule.", "test_refuses_a_blank_rule"),
        ("Cover it in tests/test_rule_limits.py.", "tests/test_rule_limits.py"),
        ("Run tests/test_rules.py::TestRules::test_refuses_a_long_rule[ascii].", "test_refuses_a_long_rule"),
    ],
)
def test_named_test_identifier_or_path_without_a_match_is_reported(
    repo: PlanTipRepo, goal: str, reported_name: str
) -> None:
    repo.append(SOURCE_FILE, "LIMIT = 3\n")

    findings = self_check.collect_findings(repo.execution(goal=goal))

    assert [(hit.check, hit.location) for hit in findings.hits] == [(self_check.NAMED_TEST_CHECK, reported_name)]


def _existing_tracked_tests(repo: PlanTipRepo) -> dict[str, Any]:
    return {
        "goal": "Keep `test_accepts_a_named_rule` and test_refuses_an_empty_rule green.",
        "description": "See tests/test_rules.py and ./tests/test_rules.py::test_accepts_a_named_rule.",
        "constraints": ["The module test_rules stays."],
    }


def _added_untracked_tests(repo: PlanTipRepo) -> dict[str, Any]:
    repo.write("tests/unit/test_rule_limits.py", "async def test_refuses_a_long_rule():\n    assert True\n")
    return {
        "acceptance_criteria": ["`test_refuses_a_long_rule` passes."],
        "constraints": ["New cases go in unit/test_rule_limits.py, the module test_rule_limits."],
    }


@pytest.mark.parametrize("arrange", [_existing_tracked_tests, _added_untracked_tests])
def test_named_test_with_an_existing_or_added_match_is_not_reported(
    repo: PlanTipRepo, arrange: Callable[[PlanTipRepo], dict[str, Any]]
) -> None:
    intent = arrange(repo)

    assert self_check.collect_findings(repo.execution(**intent)).hits == ()


def test_named_path_matches_only_on_a_path_segment_boundary() -> None:
    test_files = ["apps/tool/tests/test_rules.py"]

    assert self_check.unmatched_named_paths({"tests/test_rules.py", "test_rules.py"}, test_files) == set()
    assert self_check.unmatched_named_paths({"st_rules.py", "other/test_rules.py", "rules.py"}, test_files) == {
        "st_rules.py",
        "other/test_rules.py",
        "rules.py",
    }


def test_words_that_are_not_test_names_are_not_extracted() -> None:
    texts = [
        "Put the run in self_check_base_tests.py and keep latest_results, contest_winner and pytest as they are.",
        "The directory test_data/sample.txt, the helper apps/tool/test_helpers/util.py and tests/ stay.",
        "Files matching test_executor_*.py, the flag test_mode=targeted, <test_name> and test_ are not names.",
    ]

    assert self_check.tests_named_in(texts) == (set(), set())


def test_intent_text_reads_strings_and_lists_and_ignores_other_values() -> None:
    texts = self_check.intent_texts(
        {"goal": "one goal", "description": 7, "acceptance_criteria": ["first", 2, "third"], "scope": ["src/"]}
    )

    assert (texts["goal"], texts["acceptance_criteria"]) == (["one goal"], ["first", "third"])
    assert (texts["description"], texts["constraints"]) == ([], [])
    assert self_check.intent_texts(None) == {name: [] for name in self_check.INTENT_TEXT_FIELDS}


def _two_hit_execution(repo: PlanTipRepo) -> SimpleNamespace:
    repo.append(SOURCE_FILE, f"{SLEEPING_TOKEN.sample}\n")
    return repo.execution(goal="Add `test_refuses_a_blank_rule`.", constraints=_naming(SLEEPING_TOKEN))


def test_hits_start_one_repair_turn_and_the_recheck_records_what_remains(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = _two_hit_execution(repo)
    turn = RepairTurnFake(lambda: repo.write(SOURCE_FILE, BASE_SOURCE))
    monkeypatch.setattr(self_check, "run_agent_turn", turn)

    fields = self_check.run_self_check(run)

    assert len(turn.prompts) == 1
    assert f"{SOURCE_FILE}:3" in turn.prompts[0]
    assert "test_refuses_a_blank_rule" in turn.prompts[0]
    assert "keep a verdict change the intent asks for" in turn.prompts[0]
    assert "Do not commit, push, switch branches or edit the ledger." in turn.prompts[0]
    assert _hit_counts(fields) == (2, 1)
    assert isinstance(fields[self_check.SECONDS_FIELD], float)
    assert list(fields) == SELF_CHECK_FIELDS
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        "Self-check: 2 hit(s) found, 1 remaining",
        "- named test: test_refuses_a_blank_rule: the intent names this test and no added or existing test matches it",
    ]
    assert captured.err == ""
    assert run.exec_status == "success"


def test_no_hit_starts_no_turn_and_prints_nothing(
    repo: PlanTipRepo, repair_turn: RepairTurnFake, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.append(SOURCE_FILE, "LIMIT = 3\n")
    run = repo.execution(goal="Keep `test_accepts_a_named_rule` green.", constraints=_naming(SLEEPING_TOKEN))

    fields = self_check.run_self_check(run)

    assert repair_turn.prompts == []
    assert _hit_counts(fields) == (0, 0)
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


def test_more_remaining_hits_than_the_print_limit_are_counted_and_cut(
    repo: PlanTipRepo, repair_turn: RepairTurnFake, capsys: pytest.CaptureFixture[str]
) -> None:
    hit_count = self_check.PRINTED_HIT_LIMIT + 2
    repo.append(SOURCE_FILE, f"{SLEEPING_TOKEN.sample}\n" * hit_count)

    fields = self_check.run_self_check(repo.execution(constraints=_naming(SLEEPING_TOKEN)))

    assert fields[self_check.HITS_REMAINING_FIELD] == hit_count
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) == self_check.PRINTED_HIT_LIMIT + 2
    assert printed[-1] == "- and 2 more"


def _runner_that_cannot_start() -> None:
    raise RuntimeError("the runner could not start")


@pytest.mark.parametrize(
    ("turn_in", "warning"),
    [
        (
            lambda repo: RepairTurnFake(_runner_that_cannot_start),
            "repair turn could not run (RuntimeError: the runner could not start); continuing.",
        ),
        (
            lambda repo: RepairTurnFake(verdict=Verdict("agent_failed", reason="agent turn exited with code 1")),
            "repair turn failed: agent turn exited with code 1; continuing.",
        ),
        (
            lambda repo: RepairTurnFake(lambda: repo.git(["checkout", "-q", "-b", "moved-branch"])),
            "repair turn moved the HEAD branch; continuing.",
        ),
    ],
    ids=["raising-turn", "failed-verdict", "moved-branch"],
)
def test_failed_or_branch_moving_repair_turn_is_logged_and_the_fields_are_returned(
    repo: PlanTipRepo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    turn_in: Callable[[PlanTipRepo], RepairTurnFake],
    warning: str,
) -> None:
    run = _two_hit_execution(repo)
    turn = turn_in(repo)
    monkeypatch.setattr(self_check, "run_agent_turn", turn)

    fields = self_check.run_self_check(run)

    assert len(turn.prompts) == 1
    assert _hit_counts(fields) == (2, 2)
    assert capsys.readouterr().err.splitlines() == [f"Warning: the self-check {warning}"]
    assert run.exec_status == "success"


def test_failing_git_is_logged_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repair_turn: RepairTurnFake, capsys: pytest.CaptureFixture[str]
) -> None:
    def failing_git(args: list[str]) -> str:
        raise subprocess.CalledProcessError(128, ["git", *args], stderr="fatal: not a git repository")

    monkeypatch.setattr(self_check, "_entrypoint_git_runner", lambda repo_dir: failing_git)
    intent = {"goal": "Add `test_refuses_a_blank_rule`.", "constraints": _naming(SLEEPING_TOKEN)}
    run = SimpleNamespace(repo_dir=str(tmp_path), plan_tip="a" * 40, intent_data=intent, exec_status="success")

    fields = self_check.run_self_check(run)

    assert repair_turn.prompts == []
    assert _hit_counts(fields) == (0, 0)
    warnings = capsys.readouterr().err.splitlines()
    assert [warning.split(" could not run ")[0] for warning in warnings] == [
        "Warning: the self-check step 'change set'",
        "Warning: the self-check step 'named test'",
    ]
    assert all("CalledProcessError" in warning for warning in warnings)
    assert run.exec_status == "success"


FAILED_COPY_CASE = f"{BASE_COPY_FILE}::test_accepts_a_named_rule"
FAILED_BASE_CASE_SUMMARY = (
    "=========================== short test summary info ============================\n"
    f"FAILED {BASE_COPY_FILE}::test_accepts_a_named_rule - AssertionError: assert False\n"
    "1 failed, 1 passed in 0.01s\n"
)


def _session_that_must_not_run(*session_arguments: Any) -> subprocess.CompletedProcess[str]:
    raise AssertionError(f"no base test may run here, got {session_arguments}")


def _git_that_must_not_run(args: list[str]) -> str:
    raise AssertionError(f"no git command may run here, got {args}")


def test_base_case_that_fails_against_the_head_is_listed_and_an_unchanged_one_is_not(repo: PlanTipRepo) -> None:
    change_set = _change_the_rule_and_its_test(repo)
    session = SessionFake(1, FAILED_BASE_CASE_SUMMARY)

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, change_set, repo.git, session)

    assert report == base_tests.BaseVerdictReport(changed_test_cases=(CHANGED_BASE_CASE,))
    assert session.argument_lists == [rerun_ids_command((BASE_COPY_FILE,)), rerun_ids_command((FAILED_COPY_CASE,))]
    assert session.working_directories == [str(repo.root)] * 2
    assert session.copy_contents == [BASE_TEST] * 2


@pytest.mark.parametrize(
    ("returncode", "output", "changed_test_cases"),
    [
        (0, "2 passed in 0.01s\n", ()),
        (5, "no tests ran in 0.01s\n", ()),
        (
            1,
            f"FAILED {BASE_COPY_FILE}::TestRules::test_long[ascii-7] - assert 1 == 2\n",
            (f"{TEST_FILE}::TestRules::test_long[ascii-7]",),
        ),
        (2, f"ERROR {BASE_COPY_FILE} - ImportError: cannot import name 'accepts'\n", (TEST_FILE,)),
        (
            1,
            f"ERROR {BASE_COPY_FILE}::test_refuses_an_empty_rule - fixture 'rule' not found\n",
            (f"{TEST_FILE}::test_refuses_an_empty_rule",),
        ),
        (3, "INTERNALERROR> the run stopped\n", (f"{TEST_FILE} (pytest exit code 3)",)),
    ],
)
def test_child_result_maps_to_changed_cases_under_the_original_path(
    repo: PlanTipRepo, returncode: int, output: str, changed_test_cases: tuple[str, ...]
) -> None:
    change_set = _change_the_rule_and_its_test(repo)
    session = SessionFake(returncode, output)

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, change_set, repo.git, session)

    assert report.changed_test_cases == changed_test_cases


@pytest.mark.parametrize(
    "change_set",
    [
        [SOURCE_FILE, LEGACY_SOURCE_FILE],
        [TEST_FILE, "tests/test_rule_limits.py"],
        [TEST_FILE, "docs/rules.md", "src/rules.txt"],
        [TEST_FILE, TEST_FIXTURES_FILE, "tests/helpers/builders.py", "tests/unit/rules_test.py"],
        [],
    ],
)
def test_source_only_change_and_test_only_change_run_no_base_test(tmp_path: Path, change_set: list[str]) -> None:
    report = base_tests.changed_base_verdicts(
        str(tmp_path), "a" * 40, change_set, _git_that_must_not_run, _session_that_must_not_run
    )

    assert report == base_tests.BaseVerdictReport()


def _changed_source_module_named_as_a_test(repo: PlanTipRepo) -> list[str]:
    repo.replace(SOURCE_MODULE_NAMED_AS_A_TEST, "return 1", "return 2")
    return [SOURCE_MODULE_NAMED_AS_A_TEST, TEST_FILE]


def _new_source_module_named_as_a_test(repo: PlanTipRepo) -> list[str]:
    repo.write("src/pkg/test_slots.py", "def free_slots():\n    return 3\n")
    return ["src/pkg/test_slots.py", TEST_FILE]


def _source_modules_named_as_tests_ahead_of_the_test_file(repo: PlanTipRepo) -> list[str]:
    repo.replace(SOURCE_FILE, BASE_SOURCE_RULE, "return rule == 'strict'")
    return [SOURCE_FILE, *SOURCE_MODULES_NAMED_AS_TESTS, TEST_FILE]


@pytest.mark.parametrize(
    "arrange",
    [
        _changed_source_module_named_as_a_test,
        _new_source_module_named_as_a_test,
        _source_modules_named_as_tests_ahead_of_the_test_file,
    ],
)
def test_source_module_named_as_a_test_counts_as_changed_source_and_is_never_run(
    repo: PlanTipRepo, arrange: Callable[[PlanTipRepo], list[str]]
) -> None:
    for module in SOURCE_MODULES_NAMED_AS_TESTS:
        repo.write(module, "def measure():\n    return 1\n")
    repo.commit_as_plan_tip()
    change_set = arrange(repo)
    session = SessionFake()

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, change_set, repo.git, session)

    assert report == base_tests.BaseVerdictReport()
    assert session.argument_lists == [rerun_ids_command((BASE_COPY_FILE,))]


def test_test_file_outside_a_tests_directory_is_a_test_file_when_its_plan_tip_defines_a_test(repo: PlanTipRepo) -> None:
    repo.write(COLOCATED_TEST_FILE, "def test_colocated_rule():\n    assert True\n")
    repo.commit_as_plan_tip()
    repo.append(COLOCATED_TEST_FILE, "\n\ndef test_second_colocated_rule():\n    assert True\n")
    session = SessionFake()

    test_only_report = base_tests.changed_base_verdicts(
        str(repo.root), repo.plan_tip, [TEST_FILE, COLOCATED_TEST_FILE], repo.git, _session_that_must_not_run
    )
    report = base_tests.changed_base_verdicts(
        str(repo.root), repo.plan_tip, [SOURCE_FILE, TEST_FILE, COLOCATED_TEST_FILE], repo.git, session
    )

    assert (test_only_report, report) == (base_tests.BaseVerdictReport(), base_tests.BaseVerdictReport())
    assert session.argument_lists == [
        rerun_ids_command((COLOCATED_BASE_COPY_FILE,)),
        rerun_ids_command((BASE_COPY_FILE,)),
    ]


def test_added_test_file_outside_a_tests_directory_is_a_test_file_when_its_worktree_defines_a_test(
    repo: PlanTipRepo,
) -> None:
    repo.write(ADDED_COLOCATED_TEST_FILE, "def test_added_colocated_rule():\n    assert True\n")
    repo.replace(TEST_FILE, BASE_TEST_ASSERTION, "assert accepts('strict')")
    session = SessionFake()

    test_only_report = base_tests.changed_base_verdicts(
        str(repo.root), repo.plan_tip, [ADDED_COLOCATED_TEST_FILE, TEST_FILE], repo.git, _session_that_must_not_run
    )
    report = base_tests.changed_base_verdicts(
        str(repo.root), repo.plan_tip, [SOURCE_FILE, ADDED_COLOCATED_TEST_FILE, TEST_FILE], repo.git, session
    )

    assert (test_only_report, report) == (base_tests.BaseVerdictReport(), base_tests.BaseVerdictReport())
    assert session.argument_lists == [rerun_ids_command((BASE_COPY_FILE,))]


def test_test_file_without_a_base_version_is_skipped(repo: PlanTipRepo, repair_turn: RepairTurnFake) -> None:
    repo.replace(SOURCE_FILE, BASE_SOURCE_RULE, "return rule == 'strict'")
    repo.write("tests/test_rules_strict.py", "def test_accepts_a_strict_rule():\n    assert True\n")
    repo.write("tests/unit/test_rules.py", "def test_accepts_a_nested_rule():\n    assert True\n")
    change_set = [SOURCE_FILE, "tests/test_rules_strict.py", "tests/unit/test_rules.py"]
    session = SessionFake()

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, change_set, repo.git, session)

    assert report == base_tests.BaseVerdictReport()
    assert session.argument_lists == [rerun_ids_command((TEST_FILE,))]
    assert self_check.collect_findings(repo.execution()).hits == ()


MISSING_RUNNER = OSError("the test runner is not installed")
TIME_LIMIT_REACHED = subprocess.TimeoutExpired(["pytest"], 600.0)


@pytest.mark.parametrize(
    ("session_outcome", "raised", "unrun_test_files"),
    [
        ({"returncode": 0}, None, ()),
        ({"returncode": 1, "stdout": FAILED_BASE_CASE_SUMMARY}, None, ()),
        ({"failure": TIME_LIMIT_REACHED}, None, ((TEST_FILE, base_tests.STOPPED_BY_BUDGET),)),
        ({"failure": MISSING_RUNNER}, OSError, ()),
    ],
    ids=["passing", "failing", "timeout", "missing-runner"],
)
def test_base_copy_is_removed_after_success_failure_and_timeout(
    repo: PlanTipRepo,
    session_outcome: dict[str, Any],
    raised: type[Exception] | None,
    unrun_test_files: tuple[tuple[str, str], ...],
) -> None:
    change_set = _change_the_rule_and_its_test(repo)
    listing_before = repo.listing()
    session = SessionFake(**session_outcome)

    if raised is None:
        report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, change_set, repo.git, session)
        assert report.unrun_test_files == unrun_test_files
    else:
        with pytest.raises(raised):
            base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, change_set, repo.git, session)

    assert set(session.copy_contents) == {BASE_TEST}
    assert repo.listing() == listing_before
    assert BASE_COPY_FILE not in listing_before


def _directory_of_the_test_file_removed(repo: PlanTipRepo, outside: Path) -> None:
    for entry in sorted((repo.root / "tests").iterdir()):
        entry.unlink()
    (repo.root / "tests").rmdir()


def _directory_of_the_test_file_links_outside_the_worktree(repo: PlanTipRepo, outside: Path) -> None:
    _directory_of_the_test_file_removed(repo, outside)
    (repo.root / "tests").symlink_to(outside, target_is_directory=True)


@pytest.mark.parametrize(
    "arrange",
    [
        lambda repo, outside: repo.write(BASE_COPY_FILE, "KEPT = True\n"),
        _directory_of_the_test_file_removed,
        _directory_of_the_test_file_links_outside_the_worktree,
    ],
    ids=["copy-name-taken", "directory-removed", "directory-links-outside"],
)
def test_base_file_whose_copy_has_no_free_place_is_not_run(
    repo: PlanTipRepo, tmp_path_factory: pytest.TempPathFactory, arrange: Callable[[PlanTipRepo, Path], None]
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    repo.replace(SOURCE_FILE, BASE_SOURCE_RULE, "return rule == 'strict'")
    arrange(repo, outside)
    listing_before = repo.listing()

    report = base_tests.changed_base_verdicts(
        str(repo.root), repo.plan_tip, [SOURCE_FILE, TEST_FILE], repo.git, _session_that_must_not_run
    )

    assert report == base_tests.BaseVerdictReport(unrun_test_files=((TEST_FILE, base_tests.NO_FREE_PLACE),))
    assert repo.listing() == listing_before
    assert list(outside.iterdir()) == []


def test_stray_base_copy_is_never_collected_by_default_discovery() -> None:
    copy_names = [base_tests.base_copy_name(path) for path in (TEST_FILE, "tests/rules_test.py")]

    assert copy_names == ["base_copy_test_rules_verdicts.py", "base_copy_rules_test_verdicts.py"]
    assert not any(self_check._is_test_module(name) for name in copy_names)


def test_failing_test_runner_is_logged_and_the_status_is_unchanged(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, repair_turn: RepairTurnFake, capsys: pytest.CaptureFixture[str]
) -> None:
    _change_the_rule_and_its_test(repo)
    listing_before = repo.listing()
    monkeypatch.setattr(base_tests, "run_in_process_group", SessionFake(failure=MISSING_RUNNER))
    run = repo.execution()

    fields = self_check.run_self_check(run)

    assert _hit_counts(fields) == (0, 0)
    assert repair_turn.prompts == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        "Warning: the self-check step 'changed verdict' could not run "
        "(OSError: the test runner is not installed); continuing."
    ]
    assert run.exec_status == "success"
    assert repo.listing() == listing_before


def test_changed_verdict_is_a_hit_that_starts_the_repair_turn(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, repair_turn: RepairTurnFake, capsys: pytest.CaptureFixture[str]
) -> None:
    _change_the_rule_and_its_test(repo)
    monkeypatch.setattr(base_tests, "run_in_process_group", SessionFake(1, FAILED_BASE_CASE_SUMMARY))

    fields = self_check.run_self_check(repo.execution())

    hit_line = (
        f"- changed verdict: {CHANGED_BASE_CASE}: this test case of the plan tip no longer passes against the change"
    )
    assert _hit_counts(fields) == (1, 1)
    assert len(repair_turn.prompts) == 1
    assert hit_line in repair_turn.prompts[0]
    assert capsys.readouterr().out.splitlines() == ["Self-check: 1 hit(s) found, 1 remaining", hit_line]


def test_stopped_file_is_printed_without_counting_or_starting_the_repair_turn(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, repair_turn: RepairTurnFake, capsys: pytest.CaptureFixture[str]
) -> None:
    _change_the_rule_and_its_test(repo)
    monkeypatch.setattr(base_tests, "run_in_process_group", SessionFake(failure=TIME_LIMIT_REACHED))

    fields = self_check.run_self_check(repo.execution())

    hit_line = f"- unrun test file: {TEST_FILE}: {base_tests.STOPPED_BY_BUDGET}"
    assert _hit_counts(fields) == (0, 0)
    assert repair_turn.prompts == []
    assert capsys.readouterr().out.splitlines() == ["Self-check: 0 hit(s) found, 0 remaining", hit_line]


class ChildPytestUnderTheRunningInterpreter:
    def __init__(self) -> None:
        self.working_directories: list[str] = []
        self.environments: list[dict[str, str]] = []

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        self.working_directories.append(cwd)
        self.environments.append(dict(env))
        interpreter_prefix = ["uv", "run", "--no-sync", "python"]
        assert argv[: len(interpreter_prefix)] == interpreter_prefix
        child_env = {name: value for name, value in env.items() if not name.startswith("PYTEST_")}
        child_argv = [sys.executable, *argv[len(interpreter_prefix) :]]
        return run_in_process_group(child_argv, cwd, timeout, child_env)


def test_base_version_runs_in_a_child_pytest_under_the_worktree_environment(repo: PlanTipRepo) -> None:
    repo.write(LOCK_FILE, "version = 1\n")
    change_set = _change_the_rule_and_its_test(repo)
    status_before, listing_before = repo.git(WORKTREE_STATUS), repo.listing()
    session = ChildPytestUnderTheRunningInterpreter()

    report = base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, change_set, repo.git, session)

    assert report == base_tests.BaseVerdictReport(changed_test_cases=(CHANGED_BASE_CASE,))
    assert session.working_directories == [str(repo.root)] * 2
    assert session.environments[0][FROZEN_ENV_NAME] == "1"
    assert session.environments[0]["PYTHONDONTWRITEBYTECODE"] == "1"
    assert repo.git(WORKTREE_STATUS) == status_before
    assert repo.listing() == listing_before
    assert BASE_COPY_FILE not in listing_before


MEASURED_TEST_FIELDS = {"test_pass_rate": 1.0, "tests_passed": 4, "test_source": "stage_3"}
RUN_STATE_BEFORE_THE_WORK_CHECK = {"plan_branch": FLOW_BRANCH, "failure_reason": "", "summary": "", "notes_path": ""}
AGENT_OUTPUT_STATE = {"notes_report": None, "_stage_timer": None, "agent_output_text": "", "agent_output_bytes": 0}


class WorkCheck:
    def __init__(self, repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.repair_turn = RepairTurnFake(lambda: self.calls.append("repair turn"))
        self.repo = repo
        self.monkeypatch = monkeypatch
        effective_diff = executor_git.has_effective_diff
        monkeypatch.setattr(executor_git, "has_effective_diff", self._recorded("empty-diff guard", effective_diff))
        monkeypatch.setattr(
            executor_outcome.seams,
            "measure_run_tests",
            self._recorded("measurement", lambda run, fixer: dict(MEASURED_TEST_FIELDS)),
        )
        monkeypatch.setattr(executor_outcome, "finalise_execution_notes", lambda notes_path, report: True)
        monkeypatch.setattr(executor_outcome, "_probe_git_repo", lambda repo_dir: (True, ""))
        monkeypatch.setattr(executor_outcome, "_entrypoint_git_runner", _git_without_command_trace)
        monkeypatch.setattr(executor_outcome.WorkChecker, "_converge_markdown", lambda checker: None)

    def _recorded(self, call_name: str, call: Callable[..., Any]) -> Callable[..., Any]:
        def recorded_call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(call_name)
            return call(*args, **kwargs)

        return recorded_call

    def checked_execution(self, exec_status: str = "success", **intent: Any) -> SimpleNamespace:
        run = self.repo.execution(**intent)
        vars(run).update(exec_status=exec_status, **RUN_STATE_BEFORE_THE_WORK_CHECK, **AGENT_OUTPUT_STATE)
        executor_outcome.WorkChecker(run).check_work()
        return run


@pytest.fixture
def work_check(repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch) -> WorkCheck:
    check = WorkCheck(repo, monkeypatch)
    monkeypatch.setattr(self_check, "run_agent_turn", check.repair_turn)
    return check


def test_work_checker_runs_one_repair_turn_after_the_guard_and_before_the_measurement(work_check: WorkCheck) -> None:
    work_check.repo.append(SOURCE_FILE, "LIMIT = 3\n")

    run = work_check.checked_execution(goal="Add `test_refuses_a_blank_rule`.")

    assert work_check.calls == ["empty-diff guard", "repair turn", "measurement"]
    assert len(work_check.repair_turn.prompts) == 1
    assert list(run.test_fields) == [*MEASURED_TEST_FIELDS, *SELF_CHECK_FIELDS_WITH_BASE_TEST_RUNS]
    assert _hit_counts(run.test_fields) == (1, 1)
    assert isinstance(run.test_fields[self_check.SECONDS_FIELD], float)
    assert {name: run.test_fields[name] for name in MEASURED_TEST_FIELDS} == MEASURED_TEST_FIELDS


@pytest.mark.parametrize(
    ("exec_status", "added_source", "recorded_status"),
    [("failure", "LIMIT = 3\n", "failure"), ("success", "", executor_git.EMPTY_DIFF_STATUS)],
    ids=["failed-turn", "empty-diff"],
)
def test_failed_or_empty_diff_execution_skips_the_self_check_and_records_no_field(
    work_check: WorkCheck, exec_status: str, added_source: str, recorded_status: str
) -> None:
    work_check.repo.append(SOURCE_FILE, added_source)

    run = work_check.checked_execution(exec_status, goal="Add `test_refuses_a_blank_rule`.")

    assert run.exec_status == recorded_status
    assert work_check.repair_turn.prompts == []
    assert work_check.calls[-1] == "measurement"
    assert run.test_fields == MEASURED_TEST_FIELDS


def _raising_change_set(*args: Any, **kwargs: Any) -> list[str]:
    raise RuntimeError("git diff failed")


@pytest.mark.parametrize(
    ("change_set_reader", "recorded_hits", "warning"),
    [(self_check.changed_paths, (1, 1), ""), (_raising_change_set, (0, 0), "(RuntimeError: git diff failed)")],
    ids=["remaining-hit", "raising-check"],
)
def test_remaining_hits_and_a_raising_check_leave_the_execution_status_unchanged(
    work_check: WorkCheck,
    capsys: pytest.CaptureFixture[str],
    change_set_reader: Callable[..., list[str]],
    recorded_hits: tuple[int, int],
    warning: str,
) -> None:
    work_check.repo.append(SOURCE_FILE, f"{SLEEPING_TOKEN.sample}\n")
    work_check.monkeypatch.setattr(self_check, "changed_paths", change_set_reader)

    run = work_check.checked_execution(constraints=_naming(SLEEPING_TOKEN))

    assert (run.exec_status, run.failure_reason) == ("success", "")
    assert _hit_counts(run.test_fields) == recorded_hits
    assert work_check.calls[-1] == "measurement"
    assert warning in capsys.readouterr().err


def test_no_hit_adds_no_agent_turn_and_only_the_four_fields_and_its_base_test_runs(
    work_check: WorkCheck, capsys: pytest.CaptureFixture[str]
) -> None:
    work_check.repo.append(SOURCE_FILE, "LIMIT = 3\n")

    run = work_check.checked_execution(goal="Keep `test_accepts_a_named_rule` green.")

    assert work_check.calls == ["empty-diff guard", "measurement"]
    assert work_check.repair_turn.prompts == []
    assert [
        name for name in run.test_fields if name not in MEASURED_TEST_FIELDS
    ] == SELF_CHECK_FIELDS_WITH_BASE_TEST_RUNS
    assert _hit_counts(run.test_fields) == (0, 0)
    captured = capsys.readouterr()
    _assert_each_base_test_run_printed_once(captured.out, run.test_fields[TEST_RUNS_KEY])
    assert (_without_base_test_run_lines(captured.out), captured.err) == ([], "")
