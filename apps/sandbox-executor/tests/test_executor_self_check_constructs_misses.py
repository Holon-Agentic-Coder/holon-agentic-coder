from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.entrypoint.executor import self_check
from sandbox_executor.entrypoint.executor import self_check_base_tests as base_tests
from sandbox_executor.entrypoint.executor import self_check_constructs as constructs
from sandbox_executor.entrypoint.executor import self_check_plan_tip as plan_tip_check
from sandbox_executor.entrypoint.executor import self_check_python_constructs as python_constructs
from sandbox_executor.entrypoint.test_failure_classify import RerunResult

from tests.executor_fixtures import PlanTipRepo, PlanTipRunFake, RepairTurnFake, SessionFake, _git_without_command_trace

SOURCE_FILE = "src/rules.py"
SHELL_SCRIPT = "scripts/run.sh"
EXTENSIONLESS_SCRIPT = "scripts/wait"
FLOW_BRANCH = "flow-branch"
BASE_SOURCE = "def accepts(rule):\n    return bool(rule)\n"
PLAN_TIP_FILES = {SOURCE_FILE: BASE_SOURCE, SHELL_SCRIPT: "#!/bin/sh\necho start\n"}
NO_SLEEPS = "No sleeps."
SLEEP_DETAIL = f"{constructs.SLEEPING_CALL} `{'.'.join(('time', 'sleep'))}`"
SHELL_SLEEP_DETAIL = f"{constructs.SLEEPING_CALL} `sleep`"
ENVIRONMENT_DETAIL = f"{constructs.ENVIRONMENT_READ} `{'.'.join(('os', 'environ'))}`"
HANDLER_DETAIL = f"{constructs.BROAD_HANDLER} `{' '.join(('except', 'Exception'))}`"
GETENV_TOKEN = next(token for token in constructs.FORBIDDEN_TOKENS if token.literal.endswith("getenv"))

GOAL_WORDINGS = [
    ("No sleeps.", constructs.SLEEPING_CALL),
    ("Tests must not sleep", constructs.SLEEPING_CALL),
    ("Do not read environment variables", constructs.ENVIRONMENT_READ),
    ("Never catch Exception", constructs.BROAD_HANDLER),
    ("Do not add comments", constructs.COMMENT),
    ("Tests never sleep for real", constructs.SLEEPING_CALL),
    ("The pid wait uses no sleep and no retry", constructs.SLEEPING_CALL),
    ("The rule never reads the environment", constructs.ENVIRONMENT_READ),
    ("No test may sleep", constructs.SLEEPING_CALL),
    ("No unit or integration test may sleep", constructs.SLEEPING_CALL),
    ("No test or fixture may sleep", constructs.SLEEPING_CALL),
    ("Neither tests nor fixtures may sleep", constructs.SLEEPING_CALL),
    ("Under no circumstances may tests sleep", constructs.SLEEPING_CALL),
    ("Allow no sleeps", constructs.SLEEPING_CALL),
    ("May not sleep", constructs.SLEEPING_CALL),
    ("Tests must not sleep in tests that touch the network", constructs.SLEEPING_CALL),
    ("Do not read environment variables or change them", constructs.ENVIRONMENT_READ),
    ("Tests must not sleep or mock the clock", constructs.SLEEPING_CALL),
    ("Never catch Exception or change the error type", constructs.BROAD_HANDLER),
    ("Do not read environment variables or modify config files", constructs.ENVIRONMENT_READ),
    ("No sleeps in modified tests", constructs.SLEEPING_CALL),
    ("Never catch Exception in code that changes state", constructs.BROAD_HANDLER),
    ("Tests must not sleep or fake the clock", constructs.SLEEPING_CALL),
    ("Tests must not sleep if the clock is mocked", constructs.SLEEPING_CALL),
    ("No sleeps in files being modified", constructs.SLEEPING_CALL),
    ("Never catch Exception because the error type is changed", constructs.BROAD_HANDLER),
    ("Tests must not sleep once the clock is faked", constructs.SLEEPING_CALL),
    ("No sleeps or patched clocks", constructs.SLEEPING_CALL),
    ("Neither sleeps nor mocked clocks", constructs.SLEEPING_CALL),
    ("No sleeps against a patched clock", constructs.SLEEPING_CALL),
    ("No sleeps or mocked clocks", constructs.SLEEPING_CALL),
    ("No retries or stubbed sleeps", constructs.SLEEPING_CALL),
    ("No sleeps or patched timers", constructs.SLEEPING_CALL),
    ("No sleeps without the clock mocked", constructs.SLEEPING_CALL),
    ("Do not modify the environment and do not sleep", constructs.SLEEPING_CALL),
    ("Do not remove comments or add sleeps", constructs.SLEEPING_CALL),
    ("Sleeping is forbidden", constructs.SLEEPING_CALL),
    ("Comments must not be added", constructs.COMMENT),
    ("Do not add sleeps or remove comments", constructs.SLEEPING_CALL),
    ("Never sleep and never remove comments", constructs.SLEEPING_CALL),
    ("Sleeps are banned in tests", constructs.SLEEPING_CALL),
    ("Never add or change sleeps", constructs.SLEEPING_CALL),
    ("Do not add or remove comments", constructs.COMMENT),
    ("Do not use or mock sleep", constructs.SLEEPING_CALL),
    ("Do not introduce or modify environment reads", constructs.ENVIRONMENT_READ),
    ("Never run commands in a shell", constructs.SHELL_EXECUTION),
    ("Never use a shell", constructs.SHELL_EXECUTION),
    ("Do not use the shell", constructs.SHELL_EXECUTION),
    ("Do not shell out", constructs.SHELL_EXECUTION),
    ("Never call the shell", constructs.SHELL_EXECUTION),
    ("No shell", constructs.SHELL_EXECUTION),
    ("No shell in tests", constructs.SHELL_EXECUTION),
    ("Never shell", constructs.SHELL_EXECUTION),
]
PERMITTING_SENTENCES = [
    "Tests may sleep through the injected clock",
    "The sleep helper is injected",
    "Do not remove existing docstrings or comments",
    "Comments are allowed",
    "Read the environment through the resolver",
    "Exceptions are logged",
    "No Docker or network",
    "No network access in the test environment",
    "Avoid removing existing comments",
    "Never modify the shell wrapper",
    "No changes to sleep timings",
    "Do not modify existing comments",
    "Do not alter the environment handling",
    "Never move, rename or reformat the sleep helper",
    "Do not read files from the test environment",
    "Tests without a real clock may sleep",
    "No Docker and tests may sleep",
    "Tests with no real clock may sleep",
    "Tests with no network may sleep",
    "Do not set environment variables",
    "Never write environment variables",
    "No existing comments are removed",
    "No existing docstrings or comments are deleted",
    "Do not mock sleep",
    "Existing comments must not be removed",
    "Do not accidentally delete existing comments",
    "Never silently remove existing comments",
    "Do not ever modify comments",
    "Do not let existing comments be removed",
    "No comments that document behaviour are removed",
    "No existing comments removed",
    "No existing docstrings or comments deleted",
    "No existing sleep calls modified",
    "No sleeps were changed",
    "Existing comments must never be silently removed",
    "No existing comments are to be removed",
    "No existing comments are being removed",
    "No sleeps are to be changed",
    "Comments are not in the touch set",
    "Sleep is not for this change",
    "Tests sleep only when not in CI",
    "The sleep is skipped if not in CI",
    "Read the environment for tests not for production",
    "Removing existing comments is forbidden",
    "Mocking sleep is forbidden",
    "Changes to the sleep helper are forbidden",
    "No new shell scripts",
    "No new shell scripts that run tests",
    "No new shell scripts to use in CI",
    "Do not write shell scripts we call from CI",
]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PlanTipRepo:
    monkeypatch.setattr(self_check, "_entrypoint_git_runner", _git_without_command_trace)
    monkeypatch.setattr(base_tests, "run_in_process_group", SessionFake())
    monkeypatch.setattr(plan_tip_check, "BaseSnapshot", PlanTipRunFake(RerunResult(passed=True)).snapshot)
    return PlanTipRepo(tmp_path, PLAN_TIP_FILES, FLOW_BRANCH)


def _selected_classes(constraint: str) -> set[str]:
    selection = constructs.selected_constructs([constraint])
    docstring = {constructs.DOCSTRING} if selection.docstrings else set()
    comment = {constructs.COMMENT} if selection.comments else set()
    return {token.token_class for token in selection.tokens} | docstring | comment


def _construct_hits(repo: PlanTipRepo, constraint: str) -> list[tuple[str, str]]:
    findings = self_check.collect_findings(repo.execution(constraints=[constraint]))
    return [(hit.location, hit.detail) for hit in findings.hits if hit.check == constructs.FORBIDDEN_CONSTRUCT_CHECK]


@pytest.mark.parametrize(("constraint", "construct"), GOAL_WORDINGS, ids=[wording for wording, _ in GOAL_WORDINGS])
def test_each_goal_wording_selects_its_construct_class(constraint: str, construct: str) -> None:
    assert _selected_classes(constraint) == {construct}


@pytest.mark.parametrize("constraint", PERMITTING_SENTENCES)
def test_permitting_or_mentioning_sentence_selects_no_new_class(constraint: str) -> None:
    selected_by_phrase_table = {
        token_class
        for phrase, token_class in constructs.PHRASE_TOKEN_CLASSES.items()
        if phrase in constraint.casefold()
    }
    comment_phrase = any(phrase in constraint.casefold() for phrase in constructs.COMMENT_PHRASES)

    assert _selected_classes(constraint) == selected_by_phrase_table | (
        {constructs.COMMENT} if comment_phrase else set()
    )


def test_imported_sleep_name_is_reported_at_its_call(repo: PlanTipRepo) -> None:
    line_number = repo.append(SOURCE_FILE, "from time import sleep\n\n\ndef wait():\n    sleep(1)\n")

    assert _construct_hits(repo, NO_SLEEPS) == [(f"{SOURCE_FILE}:{line_number}", SLEEP_DETAIL)]


def test_aliased_time_module_sleep_is_reported_at_its_call(repo: PlanTipRepo) -> None:
    line_number = repo.append(SOURCE_FILE, "import time as t\n\n\ndef wait():\n    t.sleep(1)\n")

    assert _construct_hits(repo, "Tests must not sleep") == [(f"{SOURCE_FILE}:{line_number}", SLEEP_DETAIL)]


def test_imported_environment_mapping_is_reported_at_its_subscript(repo: PlanTipRepo) -> None:
    line_number = repo.append(SOURCE_FILE, "from os import environ\n\n\ndef home():\n    return environ['HOME']\n")

    hits = _construct_hits(repo, "Do not read environment variables")

    assert hits == [(f"{SOURCE_FILE}:{line_number}", ENVIRONMENT_DETAIL)]


def test_quoted_literal_alone_keeps_the_tree_check_to_that_name(repo: PlanTipRepo) -> None:
    async_sleep = ".".join(("asyncio", "sleep"))
    line_number = repo.append(
        SOURCE_FILE,
        f"import asyncio\nimport time\n\n\ndef wait():\n    {'.'.join(('time', 'sleep'))}(1)\n\n\n"
        "async def pause():\n"
        f"    await {async_sleep}(1)\n",
    )

    hits = _construct_hits(repo, f"Use the injected clock instead of {async_sleep}")

    assert hits == [(f"{SOURCE_FILE}:{line_number}", f"{constructs.SLEEPING_CALL} `{async_sleep}`")]


def test_environment_write_is_not_reported_by_a_read_ban(repo: PlanTipRepo) -> None:
    repo.append(SOURCE_FILE, "import os\n\n\ndef export():\n    os.putenv('HOME', '/tmp')\n")

    assert _construct_hits(repo, "Do not read environment variables") == []


def test_tuple_handler_holding_the_broad_class_is_reported_at_its_handler(repo: PlanTipRepo) -> None:
    handler = "    except (ValueError, Exception):\n"
    line_number = repo.append(
        SOURCE_FILE, f"\n\ndef guarded():\n    try:\n        return 1\n{handler}        return 0\n"
    )

    assert _construct_hits(repo, "Never catch Exception") == [(f"{SOURCE_FILE}:{line_number - 1}", HANDLER_DETAIL)]


def test_shell_sleep_command_in_a_shell_script_is_reported(repo: PlanTipRepo) -> None:
    line_number = repo.append(SHELL_SCRIPT, "sleep 5\n")

    assert _construct_hits(repo, NO_SLEEPS) == [(f"{SHELL_SCRIPT}:{line_number}", SHELL_SLEEP_DETAIL)]


def test_shell_sleep_command_in_an_extensionless_bash_script_is_reported(repo: PlanTipRepo) -> None:
    repo.write(EXTENSIONLESS_SCRIPT, "#!/usr/bin/env bash\nset -eu\nsleep 5\n")

    assert _construct_hits(repo, NO_SLEEPS) == [(f"{EXTENSIONLESS_SCRIPT}:3", SHELL_SLEEP_DETAIL)]


def test_shell_sleep_command_in_a_bash_suffixed_script_is_reported(repo: PlanTipRepo) -> None:
    repo.write("scripts/wait.bash", "#!/usr/bin/env bash\nsleep 5\n")

    assert _construct_hits(repo, NO_SLEEPS) == [("scripts/wait.bash:2", SHELL_SLEEP_DETAIL)]


def _guarded_source(caught: str) -> str:
    guarded = f"def guarded():\n    try:\n        return 1\n    except (\n{caught}    ):\n        return 0\n"
    return f"{BASE_SOURCE}\n\n{guarded}"


def test_broad_class_added_on_its_own_line_of_a_handler_tuple_is_reported(repo: PlanTipRepo) -> None:
    repo.write(SOURCE_FILE, _guarded_source("        ValueError,\n"))
    repo.commit_as_plan_tip()
    repo.write(SOURCE_FILE, _guarded_source("        ValueError,\n        Exception,\n"))

    assert _construct_hits(repo, "Never catch Exception") == [(f"{SOURCE_FILE}:10", HANDLER_DETAIL)]


def test_broad_class_added_after_an_unchanged_broad_class_of_a_handler_tuple_is_reported(repo: PlanTipRepo) -> None:
    repo.write(SOURCE_FILE, _guarded_source("        Exception,\n"))
    repo.commit_as_plan_tip()
    repo.write(SOURCE_FILE, _guarded_source("        Exception,\n        BaseException,\n"))
    base_detail = f"{constructs.BROAD_HANDLER} `{' '.join(('except', 'BaseException'))}`"

    assert _construct_hits(repo, "Never catch Exception") == [(f"{SOURCE_FILE}:10", base_detail)]


def test_construct_on_an_unchanged_line_is_not_reported(repo: PlanTipRepo) -> None:
    repo.write(SOURCE_FILE, f"from time import sleep\n\n\n{BASE_SOURCE}\n\ndef wait():\n    sleep(1)\n")
    repo.commit_as_plan_tip()
    repo.append(SOURCE_FILE, "LIMIT = 3\n")

    assert _construct_hits(repo, NO_SLEEPS) == []


def test_unparseable_python_file_reports_the_line_token_and_the_unchecked_file(repo: PlanTipRepo) -> None:
    line_number = repo.append(SOURCE_FILE, f"{GETENV_TOKEN.sample}\ndef broken(:\n")

    hits = _construct_hits(repo, "The rule never reads the environment")

    token_detail = f"{GETENV_TOKEN.token_class} `{GETENV_TOKEN.literal}`"
    assert hits == [
        (SOURCE_FILE, python_constructs.UNCHECKED_DETAIL),
        (f"{SOURCE_FILE}:{line_number - 1}", token_detail),
    ]


def test_sleep_outside_command_position_or_in_a_comment_is_not_reported(repo: PlanTipRepo) -> None:
    repo.append(SHELL_SCRIPT, "echo sleep 5\n# sleep 5\n")

    assert _construct_hits(repo, NO_SLEEPS) == []


def test_extensionless_file_without_a_shell_interpreter_is_not_checked(repo: PlanTipRepo) -> None:
    repo.write("scripts/notes", "sleep 5\n")

    assert _construct_hits(repo, NO_SLEEPS) == []


def test_shell_sleep_hit_starts_the_repair_turn_and_the_recheck_counts_none(
    repo: PlanTipRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.append(SHELL_SCRIPT, "sleep 5\n")
    turn = RepairTurnFake(lambda: repo.write(SHELL_SCRIPT, PLAN_TIP_FILES[SHELL_SCRIPT]))
    monkeypatch.setattr(self_check, "run_agent_turn", turn)

    fields = self_check.run_self_check(repo.execution(constraints=[NO_SLEEPS]))

    assert f"{SHELL_SCRIPT}:3" in turn.prompts[0]
    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.HITS_REMAINING_FIELD]) == (1, 0)
