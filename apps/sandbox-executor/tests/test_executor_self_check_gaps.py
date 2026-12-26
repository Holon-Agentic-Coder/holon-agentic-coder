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
from sandbox_executor.entrypoint.executor import self_check_test_reach as test_reach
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
    phrase for phrase, token_class in constructs.PHRASE_TOKEN_CLASSES.items() if token_class != constructs.DOCSTRING
]
CHANGED_TEST_FILES = [f"tests/test_rules_{letter}.py" for letter in "edcba"]
ACCEPTS_FAILED = f"FAILED {ACCEPTS_CASE} - AssertionError: assert False\n"
REFUSES_FAILED = f"FAILED {REFUSES_CASE} - AssertionError: assert False\n"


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
    session = SessionFake(1, ACCEPTS_FAILED)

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

    report = _source_only_verdicts(repo, SessionFake(1, ACCEPTS_FAILED + REFUSES_FAILED))

    assert report.changed_test_cases == (ACCEPTS_CASE,)
    assert plan_tip_run.received_ids == [(ACCEPTS_CASE, REFUSES_CASE)]


def test_case_passing_on_the_head_rerun_is_not_listed_and_never_compared(
    repo: PlanTipRepo, plan_tip_run: PlanTipRunFake
) -> None:
    session = SessionFake(results=[(1, ACCEPTS_FAILED), (0, "1 passed in 0.01s\n")])

    assert _source_only_verdicts(repo, session) == base_tests.BaseVerdictReport()
    assert len(session.argument_lists) == 2
    assert plan_tip_run.received_ids == []


def test_case_whose_plan_tip_run_cannot_run_stays_listed(repo: PlanTipRepo, plan_tip_run: PlanTipRunFake) -> None:
    plan_tip_run.result = NOT_RUN

    report = _source_only_verdicts(repo, SessionFake(1, ACCEPTS_FAILED))

    assert report.changed_test_cases == (ACCEPTS_CASE,)


def test_whole_file_error_at_the_plan_tip_lists_an_uncomparable_entry(
    repo: PlanTipRepo, plan_tip_run: PlanTipRunFake
) -> None:
    plan_tip_run.result = RerunResult(passed=False, exit_code=2)

    report = _source_only_verdicts(repo, SessionFake(2, f"ERROR {IMPORTER_FILE} - ImportError: no accepts\n"))

    assert report == base_tests.BaseVerdictReport(
        uncomparable_test_cases=((IMPORTER_FILE, base_tests.COLLECTION_ERROR_ON_BOTH_TREES),)
    )
    assert plan_tip_run.received_ids == [(IMPORTER_FILE,)]


@pytest.mark.parametrize(
    "plan_tip_result", [RerunResult(passed=False, exit_code=3), RerunResult(passed=False, exit_code=1)]
)
def test_plan_tip_run_failing_without_a_verdict_keeps_the_case_listed(
    repo: PlanTipRepo, plan_tip_run: PlanTipRunFake, plan_tip_result: RerunResult
) -> None:
    plan_tip_run.result = plan_tip_result

    report = _source_only_verdicts(repo, SessionFake(1, ACCEPTS_FAILED))

    assert report.changed_test_cases == (ACCEPTS_CASE,)


def test_plan_tip_snapshot_runs_the_plan_tip_sources_outside_the_worktree(tmp_path: Path) -> None:
    repo = PlanTipRepo(tmp_path, PLAN_TIP_FILES, FLOW_BRANCH)
    repo.write(IMPORTER_FILE, "def test_accepts_a_named_rule():\n    assert True\n")
    session = SessionFake(1, ACCEPTS_FAILED)
    comparison = plan_tip_check.PlanTipComparison(str(repo.root), repo.plan_tip, session, deadline=float("inf"))

    assert comparison.changed_against_plan_tip((ACCEPTS_CASE,)) == plan_tip_check.PlanTipVerdicts()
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
        return subprocess.CompletedProcess(argv, 0, "", "")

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
    graph = SimpleNamespace(reach=lambda changed: (tuple(found), ()), left_out=(), unreadable=(), stopped_importers=())
    monkeypatch.setattr(base_tests, "import_graph", lambda worktree, deadline, clock, plan_tip_text: graph)

    report = base_tests.changed_base_verdicts(
        str(tmp_path),
        "a" * 40,
        [SOURCE_FILE],
        _git_that_must_not_run,
        lambda argv, cwd, timeout, env: subprocess.CompletedProcess(argv, 0, "", ""),
    )

    assert report == base_tests.BaseVerdictReport(
        unrun_test_files=tuple((path, base_tests.OVER_DISCOVERY_LIMIT) for path in found[-2:])
    )


def test_tests_past_the_source_hop_limit_are_unrun_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    graph = SimpleNamespace(
        reach=lambda changed: ((), ("tests/test_gate.py",)), left_out=(), unreadable=(), stopped_importers=()
    )
    monkeypatch.setattr(base_tests, "import_graph", lambda worktree, deadline, clock, plan_tip_text: graph)

    report = base_tests.changed_base_verdicts(
        str(tmp_path),
        "a" * 40,
        [SOURCE_FILE],
        _git_that_must_not_run,
        lambda argv, cwd, timeout, env: subprocess.CompletedProcess(argv, 0, "", ""),
    )

    assert report == base_tests.BaseVerdictReport(unrun_test_files=(("tests/test_gate.py", test_reach.PAST_HOP_LIMIT),))


def test_importers_far_beyond_the_discovery_limit_share_one_unrun_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = test_reach.LISTED_UNRUN_LIMIT + 500
    found = [f"tests/test_rules_{number:04d}.py" for number in range(base_tests.DEFAULT_IMPACTED_TEST_CAP + extra)]
    graph = SimpleNamespace(reach=lambda changed: (tuple(found), ()), left_out=(), unreadable=(), stopped_importers=())
    monkeypatch.setattr(base_tests, "import_graph", lambda worktree, deadline, clock, plan_tip_text: graph)

    report = base_tests.changed_base_verdicts(
        str(tmp_path),
        "a" * 40,
        [SOURCE_FILE],
        _git_that_must_not_run,
        lambda argv, cwd, timeout, env: subprocess.CompletedProcess(argv, 0, "", ""),
    )

    listed = found[base_tests.DEFAULT_IMPACTED_TEST_CAP :][: test_reach.LISTED_UNRUN_LIMIT]
    assert report.unrun_test_files == (
        *((path, base_tests.OVER_DISCOVERY_LIMIT) for path in listed),
        ("500 more test files", base_tests.OVER_DISCOVERY_LIMIT),
    )


def test_unrun_file_is_printed_and_starts_no_repair_turn(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch, repair_turn: RepairTurnFake, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.replace(SOURCE_FILE, "return bool(rule)", "return rule == 'strict'")
    repo.replace(IMPORTER_FILE, "accepts('named')", "accepts('strict')")
    repo.write("tests/base_copy_test_rules_importer_verdicts.py", "KEPT = True\n")

    fields = self_check.run_self_check(repo.execution())

    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.ERRORS_FIELD]) == (0, 0)
    assert repair_turn.prompts == []
    assert f"- unrun test file: {IMPORTER_FILE}: {base_tests.NO_FREE_PLACE}" in capsys.readouterr().out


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
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(self_check, "changed_base_verdicts", _raising)
    repo.append(SOURCE_FILE, "LIMIT = 3\n")
    turn = RepairTurnFake(lambda: repo.append(SOURCE_FILE, "OTHER = 4\n"))
    monkeypatch.setattr(self_check, "run_agent_turn", turn)
    run = repo.execution(goal="Add `test_refuses_a_blank_rule`.")

    fields = self_check.run_self_check(run)

    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.ERRORS_FIELD]) == (1, 2)
    assert len(turn.prompts) == 1
    assert run.exec_status == "success"


def test_clean_run_counts_no_error_and_starts_no_turn(repo: PlanTipRepo, repair_turn: RepairTurnFake) -> None:
    repo.append(SOURCE_FILE, "LIMIT = 3\n")

    fields = self_check.run_self_check(repo.execution(goal="Keep `test_accepts_a_named_rule` green."))

    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.ERRORS_FIELD]) == (0, 0)
    assert repair_turn.prompts == []


SAMPLE_BY_CLASS = {token.token_class: token.sample for token in reversed(constructs.FORBIDDEN_TOKENS)}
ENVIRONMENT_SAMPLE = SAMPLE_BY_CLASS[constructs.ENVIRONMENT_READ]
HANDLER_SAMPLE = SAMPLE_BY_CLASS[constructs.BROAD_HANDLER]
SHELL_SAMPLE = SAMPLE_BY_CLASS[constructs.SHELL_EXECUTION]
SUPPRESSION_SAMPLE = SAMPLE_BY_CLASS[constructs.SUPPRESSION_MARKER]
SUPPRESSION_SAMPLES = tuple(
    token.sample for token in constructs.FORBIDDEN_TOKENS if token.token_class == constructs.SUPPRESSION_MARKER
)
SLEEPING_SAMPLE = SAMPLE_BY_CLASS[constructs.SLEEPING_CALL]
EXPLAINING_LINE = "VALUE = 1  " + "# explains the value"
WHY_LINE = constructs.WHY_COMMENT_PREFIX + " the runner needs the flag."
INTERPRETER_LINE = constructs.INTERPRETER_PREFIX + "/bin/sh"
PYTHON_SAMPLE = "src/sample.py"
SHELL_SCRIPT = "scripts/run.sh"
YAML_FILE = "config/flow.yaml"
SCOPE_ONLY = "Edit only files in scope."
NO_COMMENTS = "No comments."
COMMENT_PHRASES = list(constructs.COMMENT_PHRASES)

CONSTRUCT_CASES = [
    ("Add no direct environment read.", PYTHON_SAMPLE, (ENVIRONMENT_SAMPLE,), [(1, constructs.ENVIRONMENT_READ)]),
    ("No bare except in the change.", PYTHON_SAMPLE, (HANDLER_SAMPLE,), [(1, constructs.BROAD_HANDLER)]),
    ("No shell execution.", PYTHON_SAMPLE, (SHELL_SAMPLE,), [(1, constructs.SHELL_EXECUTION)]),
    ("No suppression marker.", PYTHON_SAMPLE, (SUPPRESSION_SAMPLE,), [(1, constructs.SUPPRESSION_MARKER)]),
    ("No sleeping call.", PYTHON_SAMPLE, (SLEEPING_SAMPLE,), [(1, constructs.SLEEPING_CALL)]),
    ("No docstrings.", PYTHON_SAMPLE, (f"{QUOTES}Module text.{QUOTES}",), [(1, constructs.DOCSTRING)]),
    ("No docstrings or comments except # why: comments", PYTHON_SAMPLE, (EXPLAINING_LINE,), [(1, constructs.COMMENT)]),
    ("No test sleeps for real", PYTHON_SAMPLE, (SLEEPING_SAMPLE,), [(1, constructs.SLEEPING_CALL)]),
    ("No new environment read", PYTHON_SAMPLE, (ENVIRONMENT_SAMPLE,), [(1, constructs.ENVIRONMENT_READ)]),
    (NO_COMMENTS, SHELL_SCRIPT, (INTERPRETER_LINE, "# explains the step", "echo done"), [(2, constructs.COMMENT)]),
    ("Explanatory comments are refused.", YAML_FILE, ("# explains the key", "key: 1"), [(1, constructs.COMMENT)]),
    ("No test sleeps for real", SHELL_SCRIPT, (f"python -c '{SLEEPING_SAMPLE}'",), [(1, constructs.SLEEPING_CALL)]),
    ("No new environment read", YAML_FILE, (f'run: "{ENVIRONMENT_SAMPLE}"',), [(1, constructs.ENVIRONMENT_READ)]),
    ("Run nothing through a shell.", YAML_FILE, (f"run: {SHELL_SAMPLE}",), [(1, constructs.SHELL_EXECUTION)]),
    (SCOPE_ONLY, PYTHON_SAMPLE, (ENVIRONMENT_SAMPLE,), []),
    (SCOPE_ONLY, PYTHON_SAMPLE, (HANDLER_SAMPLE,), []),
    (SCOPE_ONLY, PYTHON_SAMPLE, (SHELL_SAMPLE,), []),
    (SCOPE_ONLY, PYTHON_SAMPLE, (SUPPRESSION_SAMPLE,), []),
    (SCOPE_ONLY, YAML_FILE, (f"run: python -c '{SLEEPING_SAMPLE}'",), []),
    ("No docstrings.", PYTHON_SAMPLE, (f"TEXT = {QUOTES}first", f"second{QUOTES}"), []),
    (SCOPE_ONLY, PYTHON_SAMPLE, (EXPLAINING_LINE,), []),
    (NO_COMMENTS, PYTHON_SAMPLE, (WHY_LINE, 'VALUE = "# kept inside a string"'), []),
    (NO_COMMENTS, SHELL_SCRIPT, (INTERPRETER_LINE, WHY_LINE, "echo done"), []),
    (NO_COMMENTS, PYTHON_SAMPLE, ("# -*- coding: utf-8 -*-", *SUPPRESSION_SAMPLES), []),
    (NO_COMMENTS, PYTHON_SAMPLE, ("# fmt: off", "VALUE = 1  # pragma: no cover"), []),
    (NO_COMMENTS, SHELL_SCRIPT, (INTERPRETER_LINE, "# shellcheck disable=SC2086", "echo $1"), []),
]


def _construct_hits(repo: PlanTipRepo, constraint: str, path: str, lines: tuple[str, ...]) -> list[tuple[int, str]]:
    repo.write(path, "\n".join(lines) + "\n")
    return sorted(
        (int(location.rpartition(":")[2]), detail.partition(" `")[0])
        for check, location, detail in _hits(repo, constraints=[constraint])
        if check == constructs.FORBIDDEN_CONSTRUCT_CHECK and location.startswith(f"{path}:")
    )


@pytest.mark.parametrize(("constraint", "path", "lines", "expected"), CONSTRUCT_CASES)
def test_construct_of_each_class_is_reported_only_when_a_constraint_states_it(
    repo: PlanTipRepo, constraint: str, path: str, lines: tuple[str, ...], expected: list[tuple[int, str]]
) -> None:
    assert _construct_hits(repo, constraint, path, lines) == expected


@pytest.mark.parametrize("phrase", COMMENT_PHRASES)
def test_each_comment_wording_reports_an_added_comment(repo: PlanTipRepo, phrase: str) -> None:
    hits = _construct_hits(repo, f"Keep {phrase} out of the change.", PYTHON_SAMPLE, (EXPLAINING_LINE,))

    assert hits == [(1, constructs.COMMENT)]


def test_comment_left_untouched_at_the_plan_tip_is_not_reported(repo: PlanTipRepo) -> None:
    repo.write(SHELL_SCRIPT, "# explains the step\necho done\n")
    repo.commit_as_plan_tip()
    repo.append(SHELL_SCRIPT, "echo again\n")

    assert _hits(repo, constraints=[NO_COMMENTS]) == []


def test_python_file_that_does_not_tokenize_holds_no_comment() -> None:
    assert list(constructs.python_comment_lines(f"TEXT = {QUOTES}never closed\n# inside\n")) == []


NEW_CASE = f"{IMPORTER_FILE}::test_rule_case[strict]"
NOT_FOUND_AT_PLAN_TIP = RerunResult(passed=False, output=f"ERROR: not found: {NEW_CASE}\n", exit_code=4)
CUT_CASE = f"{IMPORTER_FILE}::test_rule_case[a - b]"
CUT_FAILED = f"FAILED {CUT_CASE} - AssertionError: assert False\n"


def test_case_absent_at_the_plan_tip_keeps_the_other_changed_verdict(
    repo: PlanTipRepo, plan_tip_run: PlanTipRunFake
) -> None:
    plan_tip_run.result = NOT_FOUND_AT_PLAN_TIP
    plan_tip_run.by_ids = {(ACCEPTS_CASE,): PASSING_AT_PLAN_TIP}
    failed_lines = ACCEPTS_FAILED + f"FAILED {NEW_CASE} - AssertionError: assert False\n"

    report = _source_only_verdicts(repo, SessionFake(1, failed_lines))

    assert report == base_tests.BaseVerdictReport(
        changed_test_cases=(ACCEPTS_CASE,), uncomparable_test_cases=((NEW_CASE, base_tests.ABSENT_AT_PLAN_TIP),)
    )
    assert plan_tip_run.received_ids == [(ACCEPTS_CASE, NEW_CASE), (ACCEPTS_CASE,), (NEW_CASE,)]


@pytest.mark.parametrize(
    ("single_result", "changed"),
    [
        (NOT_RUN, (ACCEPTS_CASE,)),
        (RerunResult(passed=False, exit_code=3), (ACCEPTS_CASE,)),
        (RerunResult(passed=False, exit_code=1), (ACCEPTS_CASE,)),
        (RerunResult(passed=False, failing_ids=(ACCEPTS_CASE,), exit_code=1), ()),
    ],
)
def test_one_by_one_plan_tip_run_keeps_an_unrun_or_verdictless_case_and_drops_an_already_failing_one(
    plan_tip_run: PlanTipRunFake, single_result: RerunResult, changed: tuple[str, ...]
) -> None:
    plan_tip_run.result = NOT_FOUND_AT_PLAN_TIP
    plan_tip_run.by_ids = {(ACCEPTS_CASE,): single_result}
    comparison = plan_tip_check.PlanTipComparison("/worktree", "a" * 40, SessionFake(), deadline=float("inf"))

    verdicts = comparison.changed_against_plan_tip((ACCEPTS_CASE, NEW_CASE))

    assert verdicts == plan_tip_check.PlanTipVerdicts(changed, (NEW_CASE,))


def test_case_whose_id_holds_space_hyphen_space_is_listed_by_its_full_id(
    repo: PlanTipRepo, plan_tip_run: PlanTipRunFake
) -> None:
    collected = f"{CUT_CASE}\n{IMPORTER_FILE}::test_rule_case[c]\n\n2 tests collected in 0.01s\n"
    session = SessionFake(results=[(1, CUT_FAILED), (0, collected), (1, CUT_FAILED)])

    report = _source_only_verdicts(repo, session)

    assert report == base_tests.BaseVerdictReport(changed_test_cases=(CUT_CASE,))
    assert session.argument_lists[1] == [*rerun_ids_command(()), plan_tip_check.COLLECT_ONLY_FLAG, IMPORTER_FILE]
    assert session.argument_lists[2] == rerun_ids_command((CUT_CASE,))
    assert plan_tip_run.received_ids == [(CUT_CASE,)]


def test_cut_id_matching_no_single_collected_id_is_an_uncomparable_case(
    repo: PlanTipRepo, plan_tip_run: PlanTipRunFake
) -> None:
    collected = f"{CUT_CASE}\n{IMPORTER_FILE}::test_rule_case[a - c]\n"
    session = SessionFake(results=[(1, CUT_FAILED), (0, collected)])

    report = _source_only_verdicts(repo, session)

    cut_id = f"{IMPORTER_FILE}::test_rule_case[a"
    assert report == base_tests.BaseVerdictReport(uncomparable_test_cases=((cut_id, base_tests.ID_NOT_RESOLVED),))
    assert len(session.argument_lists) == 2
    assert plan_tip_run.received_ids == []


def test_uncomparable_case_is_a_reported_unrun_test_file_entry(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = base_tests.BaseVerdictReport(uncomparable_test_cases=((NEW_CASE, base_tests.ABSENT_AT_PLAN_TIP),))
    monkeypatch.setattr(self_check, "changed_base_verdicts", lambda *args: report)

    findings = self_check.collect_findings(repo.execution())

    assert findings.hits == ()
    assert [(hit.check, hit.location, hit.detail) for hit in findings.reported] == [
        (self_check.UNRUN_TEST_FILE_CHECK, NEW_CASE, base_tests.ABSENT_AT_PLAN_TIP)
    ]


def test_deleted_test_file_runs_its_plan_tip_copy_and_lists_its_failing_case(repo: PlanTipRepo) -> None:
    copy_failed = f"FAILED tests/{base_tests.base_copy_name(IMPORTER_FILE)}::test_accepts_a_named_rule - assert\n"
    session = SessionFake(1, copy_failed)
    repo.replace(SOURCE_FILE, "return bool(rule)", "return rule == 'strict'")
    (repo.root / IMPORTER_FILE).unlink()

    report = base_tests.changed_base_verdicts(
        str(repo.root), repo.plan_tip, [SOURCE_FILE, IMPORTER_FILE], repo.git, session
    )

    assert report == base_tests.BaseVerdictReport(changed_test_cases=(ACCEPTS_CASE,))
    assert session.copy_contents[0] == IMPORTER_TEST
    assert not (repo.root / IMPORTER_FILE).exists()


CHECK_SCRIPT = "scripts/check_rule.sh"
SCRIPT_TEST = "tests/test_check_rule_script.py"
SCRIPT_CASE = f"{SCRIPT_TEST}::test_script_accepts_a_named_rule"
SCRIPT_TEST_TEXT = (
    "SCRIPT = 'scripts/check_rule.sh'\n\n\ndef test_script_accepts_a_named_rule():\n    assert SCRIPT.endswith('.sh')\n"
)


@pytest.fixture
def script_repo(repo: PlanTipRepo) -> PlanTipRepo:
    repo.write(CHECK_SCRIPT, 'test -n "$1"\n')
    repo.write(SCRIPT_TEST, SCRIPT_TEST_TEXT)
    repo.commit_as_plan_tip()
    return repo


def test_shell_rule_narrowed_with_no_test_edit_lists_the_case_of_the_test_naming_it(script_repo: PlanTipRepo) -> None:
    script_repo.replace(CHECK_SCRIPT, '-n "$1"', '"$1" = strict')
    session = SessionFake(1, f"FAILED {SCRIPT_CASE} - AssertionError: assert False\n")

    report = base_tests.changed_base_verdicts(
        str(script_repo.root), script_repo.plan_tip, [CHECK_SCRIPT], script_repo.git, session
    )

    assert report == base_tests.BaseVerdictReport(changed_test_cases=(SCRIPT_CASE,))
    assert session.argument_lists[0] == rerun_ids_command((SCRIPT_TEST,))


def test_changed_shell_file_with_an_edited_test_runs_the_plan_tip_copy_of_that_test(script_repo: PlanTipRepo) -> None:
    script_repo.replace(CHECK_SCRIPT, '-n "$1"', '"$1" = strict')
    script_repo.replace(SCRIPT_TEST, "endswith('.sh')", "endswith('check_rule.sh')")
    session = SessionFake()

    assert (
        base_tests.changed_base_verdicts(
            str(script_repo.root), script_repo.plan_tip, [CHECK_SCRIPT, SCRIPT_TEST], script_repo.git, session
        )
        == base_tests.BaseVerdictReport()
    )
    assert session.argument_lists == [rerun_ids_command((f"tests/{base_tests.base_copy_name(SCRIPT_TEST)}",))]
    assert session.copy_contents == [SCRIPT_TEST_TEXT]


def test_changed_markdown_file_with_an_edited_test_runs_nothing(tmp_path: Path) -> None:
    def session_that_must_not_run(*args: Any) -> Any:
        raise AssertionError("no test may run for a Markdown change")

    report = base_tests.changed_base_verdicts(
        str(tmp_path), "a" * 40, ["docs/check_rule.md", SCRIPT_TEST], _git_that_must_not_run, session_that_must_not_run
    )

    assert report == base_tests.BaseVerdictReport()


def test_test_file_not_naming_the_changed_script_is_not_run(script_repo: PlanTipRepo) -> None:
    script_repo.write("scripts/other_rule.sh", "true\n")

    assert base_tests.tests_naming_files(str(script_repo.root), ["scripts/other_rule.sh"], script_repo.git) == []
    assert base_tests.tests_naming_files(str(script_repo.root), [CHECK_SCRIPT], script_repo.git) == [SCRIPT_TEST]


def test_test_file_naming_a_dot_prefixed_file_is_found(script_repo: PlanTipRepo) -> None:
    script_repo.write("tests/test_formatting.py", "CONFIG = '.prettierrc.json'\n")
    script_repo.commit_as_plan_tip()

    found = base_tests.tests_naming_files(str(script_repo.root), [".prettierrc.json"], script_repo.git)

    assert found == ["tests/test_formatting.py"]
    assert base_tests.tests_naming_files(str(script_repo.root), ["prettierrc.json"], script_repo.git) == []


def test_case_failing_at_the_plan_tip_under_a_rootdir_relative_id_is_not_changed(
    plan_tip_run: PlanTipRunFake,
) -> None:
    plan_tip_run.result = RerunResult(passed=False, failing_ids=(f"sandbox/{ACCEPTS_CASE}",), exit_code=1)
    comparison = plan_tip_check.PlanTipComparison("/worktree", "a" * 40, SessionFake(), deadline=float("inf"))

    verdicts = comparison.changed_against_plan_tip((ACCEPTS_CASE, REFUSES_CASE))

    assert verdicts == plan_tip_check.PlanTipVerdicts((REFUSES_CASE,))


def test_one_by_one_plan_tip_runs_stop_at_the_deadline_and_leave_the_rest_stopped(
    plan_tip_run: PlanTipRunFake,
) -> None:
    plan_tip_run.result = NOT_FOUND_AT_PLAN_TIP
    plan_tip_run.by_ids = {(ACCEPTS_CASE,): PASSING_AT_PLAN_TIP}
    readings = iter([1000.0, 1100.0])
    comparison = plan_tip_check.PlanTipComparison("/worktree", "a" * 40, SessionFake(), 1100.0, lambda: next(readings))

    verdicts = comparison.changed_against_plan_tip((ACCEPTS_CASE, NEW_CASE, REFUSES_CASE))

    assert verdicts == plan_tip_check.PlanTipVerdicts((ACCEPTS_CASE,), stopped=(NEW_CASE, REFUSES_CASE))
    assert plan_tip_run.received_ids == [(ACCEPTS_CASE, NEW_CASE, REFUSES_CASE), (ACCEPTS_CASE,)]


def test_case_stopped_by_the_budget_is_listed_with_the_budget_reason(plan_tip_run: PlanTipRunFake) -> None:
    plan_tip_run.result = NOT_FOUND_AT_PLAN_TIP
    comparison = plan_tip_check.PlanTipComparison("/worktree", "a" * 40, SessionFake(), 1100.0, lambda: 1100.0)
    failures = base_tests._HeadFailures(IMPORTER_FILE, still_failing=(NEW_CASE,))

    report = failures.listed(comparison)

    assert report == base_tests.BaseVerdictReport(uncomparable_test_cases=((NEW_CASE, base_tests.STOPPED_BY_BUDGET),))


def test_collected_ids_keep_the_run_file_ids_rebased_onto_the_run_path(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / IMPORTER_FILE).write_text(IMPORTER_TEST, encoding="utf-8")
    rootdir_id = f"sandbox/{CUT_CASE}"
    output = f"{rootdir_id}\nsandbox/tests/test_other.py::test_one\n\n2 tests collected in 0.01s\n"
    comparison = plan_tip_check.PlanTipComparison(str(tmp_path), "a" * 40, SessionFake(0, output), float("inf"))

    assert comparison.collected_ids(IMPORTER_FILE, {}) == (CUT_CASE,)


def test_head_rerun_runs_rootdir_relative_ids_by_their_run_path_and_drops_a_passing_case(
    repo: PlanTipRepo, plan_tip_run: PlanTipRunFake
) -> None:
    rootdir_failed = f"FAILED sandbox/{ACCEPTS_CASE} - AssertionError: assert False\n"
    session = SessionFake(results=[(1, rootdir_failed), (0, "")])

    report = _source_only_verdicts(repo, session)

    assert report == base_tests.BaseVerdictReport()
    assert session.argument_lists[1] == rerun_ids_command((ACCEPTS_CASE,))
    assert plan_tip_run.received_ids == []


def test_head_rerun_reporting_rootdir_relative_ids_keeps_only_the_case_failing_again(
    repo: PlanTipRepo, plan_tip_run: PlanTipRunFake
) -> None:
    both_failed = f"FAILED sandbox/{ACCEPTS_CASE} - assert\nFAILED sandbox/{REFUSES_CASE} - assert\n"
    session = SessionFake(results=[(1, both_failed), (1, f"FAILED sandbox/{ACCEPTS_CASE} - assert\n")])

    report = _source_only_verdicts(repo, session)

    assert report == base_tests.BaseVerdictReport(changed_test_cases=(ACCEPTS_CASE,))
    assert session.argument_lists[1] == rerun_ids_command((ACCEPTS_CASE, REFUSES_CASE))
    assert plan_tip_run.received_ids == [(ACCEPTS_CASE,)]
