from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.executor import self_check
from sandbox_executor.entrypoint.executor import self_check_base_tests as base_tests
from sandbox_executor.entrypoint.executor import self_check_constructs as constructs
from sandbox_executor.entrypoint.executor import self_check_plan_tip as plan_tip_check
from sandbox_executor.entrypoint.test_failure_classify import NOT_RUN, BaseSnapshot, RerunResult, rerun_ids_command

from tests.executor_fixtures import PlanTipRepo, PlanTipRunFake, RepairTurnFake, SessionFake, _git_without_command_trace

SOURCE_FILE = "src/rules.py"
IMPORTER_FILE = "tests/test_rules_importer.py"
FLOW_BRANCH = "flow-branch"
BASE_SOURCE = "def accepts(rule):\n    return bool(rule)\n"
IMPORTER_TEST = (
    "from src.rules import accepts\n\n\n"
    "def test_accepts_a_named_rule():\n    assert accepts('named')\n\n\n"
    "def test_refuses_an_empty_rule():\n    assert not accepts('')\n"
)
ACCEPTS_CASE = f"{IMPORTER_FILE}::test_accepts_a_named_rule"
REFUSES_CASE = f"{IMPORTER_FILE}::test_refuses_an_empty_rule"
PLAN_TIP_FILES = {SOURCE_FILE: BASE_SOURCE, IMPORTER_FILE: IMPORTER_TEST}
QUOTES = '"' * 3
NO_DOCSTRINGS = ["Code is self-explaining: no docstrings and no comments."]
PASSING_AT_PLAN_TIP = RerunResult(passed=True)
SLEEPING_TOKEN = next(token for token in constructs.FORBIDDEN_TOKENS if token.token_class == constructs.SLEEPING_CALL)
TOKEN_PHRASES = [
    phrase for phrase, token_class in constructs.PHRASE_TOKEN_CLASSES.items() if token_class != "docstring"
]
CHANGED_TEST_FILES = [f"tests/test_rules_{letter}.py" for letter in "edcba"]


def _failed(*cases: str) -> str:
    return "".join(f"FAILED {case} - AssertionError: assert False\n" for case in cases)


def _passing_session(argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]) -> Any:
    return subprocess.CompletedProcess(argv, 0, "", "")


def _git_that_must_not_run(args: list[str]) -> str:
    raise AssertionError(f"no git command may run here, got {args}")


@pytest.fixture
def plan_tip_run(monkeypatch: pytest.MonkeyPatch) -> PlanTipRunFake:
    fake = PlanTipRunFake(PASSING_AT_PLAN_TIP)
    monkeypatch.setattr(plan_tip_check, "BaseSnapshot", fake.snapshot)
    return fake


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plan_tip_run: PlanTipRunFake) -> PlanTipRepo:
    monkeypatch.setattr(self_check, "_entrypoint_git_runner", _git_without_command_trace)
    monkeypatch.setattr(base_tests, "run_in_process_group", SessionFake())
    return PlanTipRepo(tmp_path, PLAN_TIP_FILES, FLOW_BRANCH)


@pytest.fixture
def repair_turn(monkeypatch: pytest.MonkeyPatch) -> RepairTurnFake:
    turn = RepairTurnFake()
    monkeypatch.setattr(self_check, "run_agent_turn", turn)
    return turn


def _hits(repo: PlanTipRepo, **intent: Any) -> list[tuple[str, str, str]]:
    findings = self_check.collect_findings(repo.execution(**intent))
    return [(hit.check, hit.location, hit.detail) for hit in findings.hits]


def _source_only_verdicts(repo: PlanTipRepo, session: SessionFake) -> base_tests.BaseVerdictReport:
    repo.replace(SOURCE_FILE, "return bool(rule)", "return rule == 'strict'")
    return base_tests.changed_base_verdicts(str(repo.root), repo.plan_tip, [SOURCE_FILE], repo.git, session)


@pytest.mark.parametrize("phrase", TOKEN_PHRASES)
def test_each_phrase_selects_the_tokens_of_its_class(repo: PlanTipRepo, phrase: str) -> None:
    token_class = constructs.PHRASE_TOKEN_CLASSES[phrase]
    token = next(token for token in constructs.FORBIDDEN_TOKENS if token.token_class == token_class)
    line_number = repo.append(SOURCE_FILE, f"{token.sample}\n")

    hits = _hits(repo, constraints=[f"Add no {phrase} to the change."])

    detail = f"{token_class} `{token.literal}`"
    assert (constructs.FORBIDDEN_CONSTRUCT_CHECK, f"{SOURCE_FILE}:{line_number}", detail) in hits


def test_constraint_with_no_phrase_and_no_token_selects_nothing(repo: PlanTipRepo) -> None:
    repo.append(SOURCE_FILE, f"{SLEEPING_TOKEN.sample}\n")
    constraints = ["Edit only files in scope.", "Keep every module at or below 350 lines."]

    assert constructs.selected_constructs(constraints) == constructs.SelectedConstructs()
    assert _hits(repo, constraints=constraints) == []


def test_phrases_match_in_any_case_and_in_the_plural() -> None:
    selection = constructs.selected_constructs(["No Sleeping Calls, no BARE EXCEPT and no Docstrings."])

    assert {token.token_class for token in selection.tokens} == {constructs.SLEEPING_CALL, constructs.BROAD_HANDLER}
    assert selection.docstrings


def _module_docstring_in_an_added_file(repo: PlanTipRepo) -> str:
    repo.write("src/added.py", f"{QUOTES}Module text.{QUOTES}\n\nVALUE = 1\n")
    return "src/added.py:1"


def _class_docstring_on_an_added_line(repo: PlanTipRepo) -> str:
    line_number = repo.append(SOURCE_FILE, f"\n\nclass Rule:\n    {QUOTES}Rule text.{QUOTES}\n")
    return f"{SOURCE_FILE}:{line_number}"


def _function_docstring_on_added_lines(repo: PlanTipRepo) -> str:
    line_number = repo.append(
        SOURCE_FILE, f"\n\nasync def wait():\n    {QUOTES}First line.\n\n    Last line.{QUOTES}\n"
    )
    return f"{SOURCE_FILE}:{line_number - 2}"


def _existing_docstring_changed(repo: PlanTipRepo) -> str:
    repo.write(SOURCE_FILE, f"def accepts(rule):\n    {QUOTES}Accept a rule.\n\n    Long text.{QUOTES}\n")
    repo.commit_as_plan_tip()
    repo.replace(SOURCE_FILE, "Long text.", "Changed text.")
    return f"{SOURCE_FILE}:2"


@pytest.mark.parametrize(
    "arrange",
    [
        _module_docstring_in_an_added_file,
        _class_docstring_on_an_added_line,
        _function_docstring_on_added_lines,
        _existing_docstring_changed,
    ],
)
def test_docstring_on_an_added_line_is_reported_with_file_and_line(
    repo: PlanTipRepo, arrange: Callable[[PlanTipRepo], str]
) -> None:
    location = arrange(repo)

    assert _hits(repo, constraints=NO_DOCSTRINGS) == [(constructs.FORBIDDEN_CONSTRUCT_CHECK, location, "docstring")]


def _assigned_multi_line_string(repo: PlanTipRepo) -> list[str]:
    repo.append(SOURCE_FILE, f"\n\nTEXT = {QUOTES}first\nsecond{QUOTES}\n")
    return NO_DOCSTRINGS


def _unparseable_file(repo: PlanTipRepo) -> list[str]:
    repo.write("src/broken.py", f"def broken(:\n    {QUOTES}Text.{QUOTES}\n")
    return NO_DOCSTRINGS


def _docstring_left_untouched(repo: PlanTipRepo) -> list[str]:
    repo.write(SOURCE_FILE, f"def accepts(rule):\n    {QUOTES}Accept a rule.{QUOTES}\n    return bool(rule)\n")
    repo.commit_as_plan_tip()
    repo.append(SOURCE_FILE, "\n\nLIMIT = 3\n")
    return NO_DOCSTRINGS


def _docstring_never_mentioned(repo: PlanTipRepo) -> list[str]:
    repo.append(SOURCE_FILE, f"\n\nclass Rule:\n    {QUOTES}Rule text.{QUOTES}\n")
    return ["Edit only files in scope."]


@pytest.mark.parametrize(
    "arrange",
    [_assigned_multi_line_string, _unparseable_file, _docstring_left_untouched, _docstring_never_mentioned],
)
def test_text_that_is_not_an_added_docstring_is_not_reported(
    repo: PlanTipRepo, arrange: Callable[[PlanTipRepo], list[str]]
) -> None:
    constraints = arrange(repo)

    assert _hits(repo, constraints=constraints) == []


def test_unedited_importing_test_lists_its_broken_case_when_only_source_changes(repo: PlanTipRepo) -> None:
    session = SessionFake(1, _failed(ACCEPTS_CASE))

    report = _source_only_verdicts(repo, session)

    assert report == base_tests.BaseVerdictReport(changed_test_cases=(ACCEPTS_CASE,))
    assert session.argument_lists == [rerun_ids_command((IMPORTER_FILE,)), rerun_ids_command((ACCEPTS_CASE,))]
    assert session.copy_contents == [IMPORTER_TEST, IMPORTER_TEST]


def test_unedited_importing_test_that_passes_is_not_listed(repo: PlanTipRepo, plan_tip_run: PlanTipRunFake) -> None:
    session = SessionFake()

    assert _source_only_verdicts(repo, session) == base_tests.BaseVerdictReport()
    assert session.argument_lists == [rerun_ids_command((IMPORTER_FILE,))]
    assert plan_tip_run.received_ids == []


def test_case_failing_on_both_trees_is_not_listed(repo: PlanTipRepo, plan_tip_run: PlanTipRunFake) -> None:
    plan_tip_run.result = RerunResult(passed=False, failing_ids=(REFUSES_CASE,), exit_code=1)

    report = _source_only_verdicts(repo, SessionFake(1, _failed(ACCEPTS_CASE, REFUSES_CASE)))

    assert report.changed_test_cases == (ACCEPTS_CASE,)
    assert plan_tip_run.received_ids == [(ACCEPTS_CASE, REFUSES_CASE)]


def test_case_passing_on_the_head_rerun_is_not_listed_and_never_compared(
    repo: PlanTipRepo, plan_tip_run: PlanTipRunFake
) -> None:
    session = SessionFake(results=[(1, _failed(ACCEPTS_CASE)), (0, "1 passed in 0.01s\n")])

    assert _source_only_verdicts(repo, session) == base_tests.BaseVerdictReport()
    assert len(session.argument_lists) == 2
    assert plan_tip_run.received_ids == []


def test_case_whose_plan_tip_run_cannot_run_stays_listed(repo: PlanTipRepo, plan_tip_run: PlanTipRunFake) -> None:
    plan_tip_run.result = NOT_RUN

    report = _source_only_verdicts(repo, SessionFake(1, _failed(ACCEPTS_CASE)))

    assert report.changed_test_cases == (ACCEPTS_CASE,)


def test_whole_file_error_at_the_plan_tip_drops_the_file_level_entry(
    repo: PlanTipRepo, plan_tip_run: PlanTipRunFake
) -> None:
    plan_tip_run.result = RerunResult(passed=False, exit_code=2)

    report = _source_only_verdicts(repo, SessionFake(2, f"ERROR {IMPORTER_FILE} - ImportError: no accepts\n"))

    assert report == base_tests.BaseVerdictReport()
    assert plan_tip_run.received_ids == [(IMPORTER_FILE,)]


def test_plan_tip_snapshot_runs_the_plan_tip_sources_outside_the_worktree(tmp_path: Path) -> None:
    repo = PlanTipRepo(tmp_path, PLAN_TIP_FILES, FLOW_BRANCH)
    repo.write(IMPORTER_FILE, "def test_accepts_a_named_rule():\n    assert True\n")
    session = SessionFake(1, _failed(ACCEPTS_CASE))
    comparison = plan_tip_check.PlanTipComparison(str(repo.root), repo.plan_tip, session, deadline=float("inf"))

    assert comparison.changed_against_plan_tip((ACCEPTS_CASE,)) == ()
    assert session.copy_contents == [IMPORTER_TEST]
    assert os.path.commonpath([session.working_directories[0], str(repo.root)]) != str(repo.root)


def test_plan_tip_snapshot_environment_puts_snapshot_source_roots_first(tmp_path: Path) -> None:
    source_root = tmp_path / "root" / "apps" / "demo" / "src"
    source_root.mkdir(parents=True)

    environment = BaseSnapshot(str(tmp_path / "worktree"), "plan-tip").environment(str(tmp_path / "root"))

    assert environment["PYTHONPATH"].split(os.pathsep)[0] == str(source_root)


def test_budgeted_session_clamps_the_timeout_and_refuses_after_the_deadline() -> None:
    clock = SimpleNamespace(now=1000.0)
    timeouts: list[float] = []

    def session(argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]) -> Any:
        timeouts.append(timeout)
        return _passing_session(argv, cwd, timeout, env)

    comparison = plan_tip_check.PlanTipComparison("/worktree", "a" * 40, session, 1100.0, lambda: clock.now)
    argv = ["pytest", "tests/test_rules.py"]

    comparison.budgeted_session(argv, "/worktree", 600.0, {})
    clock.now = 1100.0

    with pytest.raises(subprocess.TimeoutExpired):
        comparison.budgeted_session(argv, "/worktree", 600.0, {})
    assert timeouts == [100.0]


class SteppingClock:
    def __init__(self, seconds_per_run: float) -> None:
        self.now = 1000.0
        self.seconds_per_run = seconds_per_run
        self.session = SessionFake()

    def monotonic(self) -> float:
        return self.now

    def __call__(self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]) -> Any:
        self.now += self.seconds_per_run
        return self.session(argv, cwd, timeout, env)


def _five_changed_test_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: SteppingClock) -> Any:
    (tmp_path / "tests").mkdir()
    monkeypatch.setattr(base_tests, "time", SimpleNamespace(monotonic=clock.monotonic))

    def git(args: list[str]) -> str:
        return "\0".join(CHANGED_TEST_FILES) + "\0" if args[0] == "ls-tree" else "def test_one():\n    assert True\n"

    return base_tests.changed_base_verdicts(str(tmp_path), "a" * 40, [SOURCE_FILE, *CHANGED_TEST_FILES], git, clock)


def test_five_changed_test_files_all_run_inside_the_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SteppingClock(100.0)

    report = _five_changed_test_files(tmp_path, monkeypatch, clock)

    assert report == base_tests.BaseVerdictReport()
    assert [argv[-1] for argv in clock.session.argument_lists] == [
        f"tests/base_copy_test_rules_{letter}_verdicts.py" for letter in "abcde"
    ]
    assert clock.session.timeouts == [600.0, 500.0, 400.0, 300.0, 200.0]
    assert list((tmp_path / "tests").iterdir()) == []


def test_every_file_left_after_the_budget_is_an_unrun_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SteppingClock(250.0)

    report = _five_changed_test_files(tmp_path, monkeypatch, clock)

    assert len(clock.session.argument_lists) == 3
    assert report.unrun_test_files == (
        ("tests/test_rules_d.py", base_tests.BUDGET_USED),
        ("tests/test_rules_e.py", base_tests.BUDGET_USED),
    )


def test_the_budget_is_600_seconds_and_no_file_count_limit_is_left() -> None:
    assert base_tests.BASE_TEST_SECONDS_BUDGET == 600.0
    assert not hasattr(base_tests, "BASE_TEST_FILE_LIMIT")


def test_stopped_importer_is_an_unrun_file(repo: PlanTipRepo) -> None:
    report = _source_only_verdicts(repo, SessionFake(failure=subprocess.TimeoutExpired(["pytest"], 600.0)))

    assert report == base_tests.BaseVerdictReport(unrun_test_files=((IMPORTER_FILE, base_tests.STOPPED_BY_BUDGET),))


def test_importers_beyond_the_discovery_limit_are_unrun_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = [f"tests/test_rules_{number:03d}.py" for number in range(base_tests.DEFAULT_IMPACTED_TEST_CAP + 2)]
    monkeypatch.setattr(base_tests, "impacted_test_files", lambda worktree, paths, cap: found)

    report = base_tests.changed_base_verdicts(
        str(tmp_path), "a" * 40, [SOURCE_FILE], _git_that_must_not_run, _passing_session
    )

    assert report == base_tests.BaseVerdictReport(
        unrun_test_files=tuple((path, base_tests.OVER_DISCOVERY_LIMIT) for path in found[-2:])
    )


def test_unrun_file_hit_starts_one_repair_turn_that_asks_to_run_the_file(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, repair_turn: RepairTurnFake
) -> None:
    repo.replace(SOURCE_FILE, "return bool(rule)", "return rule == 'strict'")
    repo.replace(IMPORTER_FILE, "accepts('named')", "accepts('strict')")
    repo.write("tests/base_copy_test_rules_importer_verdicts.py", "KEPT = True\n")

    fields = self_check.run_self_check(repo.execution())

    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.ERRORS_FIELD]) == (1, 0)
    assert len(repair_turn.prompts) == 1
    assert f"- unrun test file: {IMPORTER_FILE}: {base_tests.NO_FREE_PLACE}" in repair_turn.prompts[0]
    assert "run that test file yourself against your change and fix what fails" in repair_turn.prompts[0]


def test_test_name_found_nowhere_is_reported(repo: PlanTipRepo) -> None:
    repo.append(SOURCE_FILE, "LIMIT = 3\n")

    assert _hits(repo, goal="Record test_pass_rate on the row.") == [
        (
            self_check.NAMED_TEST_CHECK,
            "test_pass_rate",
            "the intent names this test and no added or existing test matches it",
        )
    ]


def test_bare_identifier_used_as_a_field_in_source_is_not_reported(repo: PlanTipRepo) -> None:
    repo.write("src/ledger_row.py", "ROW = {'test_pass_rate': 1.0}\n")

    assert _hits(repo, goal="Record test_pass_rate on the row.") == []


def test_node_qualified_identifier_used_in_source_is_still_reported(repo: PlanTipRepo) -> None:
    repo.write("src/ledger_row.py", "ROW = {'test_pass_rate': 1.0}\n")

    locations = [location for _check, location, _detail in _hits(repo, goal=f"Run {IMPORTER_FILE}::test_pass_rate.")]

    assert locations == ["test_pass_rate"]


def test_bare_identifiers_hold_no_path_and_no_node_separator() -> None:
    texts = ["Keep test_pass_rate, tests/test_x.py::test_named and test_sized[ascii]."]

    assert self_check.bare_test_identifiers(texts) == {"test_pass_rate", "test_sized"}


def _raising(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("the step broke")


def test_raising_step_is_counted_and_the_status_is_unchanged(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, repair_turn: RepairTurnFake
) -> None:
    monkeypatch.setattr(self_check, "changed_paths", _raising)
    run = repo.execution(goal="Keep `test_accepts_a_named_rule` green.")

    fields = self_check.run_self_check(run)

    assert fields[self_check.ERRORS_FIELD] == 1
    assert repair_turn.prompts == []
    assert run.exec_status == "success"


def test_raising_step_in_the_check_and_the_recheck_counts_twice(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, repair_turn: RepairTurnFake
) -> None:
    monkeypatch.setattr(self_check, "changed_base_verdicts", _raising)
    repo.append(SOURCE_FILE, "LIMIT = 3\n")
    run = repo.execution(goal="Add `test_refuses_a_blank_rule`.")

    fields = self_check.run_self_check(run)

    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.ERRORS_FIELD]) == (1, 2)
    assert len(repair_turn.prompts) == 1
    assert run.exec_status == "success"


def test_clean_run_counts_no_error_and_starts_no_turn(repo: PlanTipRepo, repair_turn: RepairTurnFake) -> None:
    repo.append(SOURCE_FILE, "LIMIT = 3\n")

    fields = self_check.run_self_check(repo.execution(goal="Keep `test_accepts_a_named_rule` green."))

    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.ERRORS_FIELD]) == (0, 0)
    assert repair_turn.prompts == []
