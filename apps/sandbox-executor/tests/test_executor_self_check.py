from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.conflict_resolver_verify import Verdict
from sandbox_executor.entrypoint.executor import self_check

from tests.process_helpers import checked_git

SOURCE_FILE = "src/rules.py"
LEGACY_SOURCE_FILE = "src/legacy.py"
TEST_FILE = "tests/test_rules.py"
FLOW_BRANCH = "flow-branch"
SLEEPING_TOKEN = next(token for token in self_check.FORBIDDEN_TOKENS if token.token_class == self_check.SLEEPING_CALL)
BASE_SOURCE = "def accepts(rule):\n    return bool(rule)\n"
BASE_TEST = (
    "from src.rules import accepts\n\n\n"
    "def test_accepts_a_named_rule():\n    assert accepts('named')\n\n\n"
    "async def test_refuses_an_empty_rule():\n    assert not accepts('')\n"
)
REQUIRED_TOKEN_CLASSES = {
    self_check.ENVIRONMENT_READ,
    self_check.BROAD_HANDLER,
    self_check.SHELL_EXECUTION,
    self_check.SUPPRESSION_MARKER,
    self_check.SLEEPING_CALL,
}


class PlanTipRepo:
    def __init__(self, root: Path) -> None:
        self.root = root
        checked_git(root, "init", "-q", "-b", FLOW_BRANCH)
        self.write(SOURCE_FILE, BASE_SOURCE)
        self.write(LEGACY_SOURCE_FILE, f"import time\n\n\ndef wait():\n    {SLEEPING_TOKEN.sample}\n")
        self.write(TEST_FILE, BASE_TEST)
        checked_git(root, "add", "-A")
        checked_git(root, "commit", "-q", "-m", "plan tip")
        self.plan_tip = checked_git(root, "rev-parse", "HEAD")

    def write(self, relative: str, content: str) -> None:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def append(self, relative: str, content: str) -> int:
        target = self.root / relative
        target.write_text(target.read_text(encoding="utf-8") + content, encoding="utf-8")
        return len(target.read_text(encoding="utf-8").splitlines())

    def execution(self, **intent: Any) -> SimpleNamespace:
        return SimpleNamespace(
            repo_dir=str(self.root),
            plan_tip=self.plan_tip,
            intent_data=intent,
            exec_status="success",
            args=SimpleNamespace(agent_name="fake-agent", model_name="fake-model"),
        )

    def status(self) -> str:
        return checked_git(self.root, "status", "--porcelain", "--untracked-files=all", strip=False)


def _git_without_command_trace(repo_dir: str) -> Callable[[list[str]], str]:
    def run_git(args: list[str]) -> str:
        return checked_git(repo_dir, *args, strip=False)

    return run_git


class RepairTurnFake:
    def __init__(self, repair: Callable[[], Any] = lambda: None) -> None:
        self.prompts: list[str] = []
        self._repair = repair

    def __call__(self, repo_dir: str, agent_name: str, model_name: str, prompt: str) -> Any:
        self.prompts.append(prompt)
        return self._repair()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PlanTipRepo:
    monkeypatch.setattr(self_check, "_entrypoint_git_runner", _git_without_command_trace)
    return PlanTipRepo(tmp_path)


@pytest.fixture
def repair_turn(monkeypatch: pytest.MonkeyPatch) -> RepairTurnFake:
    turn = RepairTurnFake()
    monkeypatch.setattr(self_check, "run_agent_turn", turn)
    return turn


def _naming(token: self_check.ForbiddenToken) -> list[str]:
    return ["Edit only files in scope.", f"Never add `{token.literal}` to the code."]


@pytest.mark.parametrize("token", self_check.FORBIDDEN_TOKENS, ids=lambda token: token.literal.replace(" ", "_"))
def test_named_forbidden_token_in_an_added_line_is_reported_with_file_and_line(
    repo: PlanTipRepo, token: self_check.ForbiddenToken
) -> None:
    line_number = repo.append(SOURCE_FILE, f"{token.sample}\n")

    findings = self_check.collect_findings(repo.execution(constraints=_naming(token)))

    assert findings.hits == (
        self_check.SelfCheckHit(
            self_check.FORBIDDEN_CONSTRUCT_CHECK,
            f"{SOURCE_FILE}:{line_number}",
            f"{token.token_class} `{token.literal}`",
        ),
    )


def _token_named_by_no_constraint(repo: PlanTipRepo) -> list[str]:
    repo.append(SOURCE_FILE, f"{SLEEPING_TOKEN.sample}\n")
    return _naming(self_check.FORBIDDEN_TOKENS[0])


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
        _prose_that_describes_the_class_without_its_literal,
    ],
)
def test_token_not_named_or_not_in_an_added_line_is_not_reported(
    repo: PlanTipRepo, arrange: Callable[[PlanTipRepo], list[str]]
) -> None:
    constraints = arrange(repo)

    assert self_check.collect_findings(repo.execution(constraints=constraints)).hits == ()


def test_token_named_outside_the_constraints_is_not_reported(repo: PlanTipRepo) -> None:
    repo.append(SOURCE_FILE, f"{SLEEPING_TOKEN.sample}\n")
    intent = {"goal": f"Replace `{SLEEPING_TOKEN.literal}` in the poller.", "constraints": ["Edit only scope files."]}

    assert self_check.collect_findings(repo.execution(**intent)).hits == ()


def test_the_token_table_covers_the_five_required_classes() -> None:
    assert {token.token_class for token in self_check.FORBIDDEN_TOKENS} == REQUIRED_TOKEN_CLASSES


def test_every_token_sample_holds_its_literal_and_no_literal_twice() -> None:
    literals = [token.literal for token in self_check.FORBIDDEN_TOKENS]

    assert all(token.literal in token.sample for token in self_check.FORBIDDEN_TOKENS)
    assert len(set(literals)) == len(literals)


@pytest.mark.parametrize("module_file", [self_check.__file__, __file__])
def test_no_line_of_the_self_check_or_its_test_holds_a_listed_token(module_file: str) -> None:
    lines = Path(module_file).read_text(encoding="utf-8").splitlines()

    assert [
        (number, token.literal)
        for number, line in enumerate(lines, start=1)
        for token in self_check.FORBIDDEN_TOKENS
        if token.literal in line
    ] == []


def test_untracked_code_file_counts_as_added_lines(repo: PlanTipRepo) -> None:
    repo.write("src/poller.py", f"import time\n\n\ndef poll():\n    {SLEEPING_TOKEN.sample}\n")

    findings = self_check.collect_findings(repo.execution(constraints=_naming(SLEEPING_TOKEN)))

    assert [hit.location for hit in findings.hits] == ["src/poller.py:5"]


def test_added_lines_of_a_diff_carry_the_new_file_line_numbers() -> None:
    diff_text = (
        "diff --git a/src/rules.py b/src/rules.py\nindex 1..2 100644\n--- a/src/rules.py\n+++ b/src/rules.py\n"
        "@@ -1 +1,2 @@\n-old\n+first\n+second\n@@ -7,0 +9 @@ def later():\n+third\n"
        "diff --git a/src/gone.py b/src/gone.py\ndeleted file mode 100644\n--- a/src/gone.py\n+++ /dev/null\n"
        "@@ -1 +0,0 @@\n-removed\n"
    )

    assert list(self_check.added_lines_of_diff(diff_text)) == [
        ("src/rules.py", 1, "first"),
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
    }


def _added_untracked_tests(repo: PlanTipRepo) -> dict[str, Any]:
    repo.write("tests/unit/test_rule_limits.py", "def test_refuses_a_long_rule():\n    assert True\n")
    return {
        "acceptance_criteria": ["`test_refuses_a_long_rule` passes."],
        "constraints": ["New cases go in unit/test_rule_limits.py."],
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
    assert self_check.unmatched_named_paths({"st_rules.py", "other/test_rules.py"}, test_files) == {
        "st_rules.py",
        "other/test_rules.py",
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

    assert texts == {
        "goal": ["one goal"],
        "description": [],
        "acceptance_criteria": ["first", "third"],
        "constraints": [],
    }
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
    assert fields[self_check.HITS_FOUND_FIELD] == 2
    assert fields[self_check.HITS_REMAINING_FIELD] == 1
    assert isinstance(fields[self_check.SECONDS_FIELD], float)
    assert list(fields) == [self_check.HITS_FOUND_FIELD, self_check.HITS_REMAINING_FIELD, self_check.SECONDS_FIELD]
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
    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.HITS_REMAINING_FIELD]) == (0, 0)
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


def _raising_turn(repo: PlanTipRepo) -> Any:
    raise RuntimeError("the runner could not start")


def _failed_verdict_turn(repo: PlanTipRepo) -> Verdict:
    return Verdict("agent_failed", reason="agent turn exited with code 1")


def _branch_moving_turn(repo: PlanTipRepo) -> None:
    checked_git(repo.root, "checkout", "-q", "-b", "moved-branch")


@pytest.mark.parametrize(
    ("turn_behaviour", "warning"),
    [
        (_raising_turn, "repair turn could not run (RuntimeError: the runner could not start); continuing."),
        (_failed_verdict_turn, "repair turn failed: agent turn exited with code 1; continuing."),
        (_branch_moving_turn, "repair turn moved the HEAD branch; continuing."),
    ],
)
def test_failed_or_branch_moving_repair_turn_is_logged_and_the_fields_are_returned(
    repo: PlanTipRepo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    turn_behaviour: Callable[[PlanTipRepo], Any],
    warning: str,
) -> None:
    run = _two_hit_execution(repo)
    turn = RepairTurnFake(lambda: turn_behaviour(repo))
    monkeypatch.setattr(self_check, "run_agent_turn", turn)

    fields = self_check.run_self_check(run)

    assert len(turn.prompts) == 1
    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.HITS_REMAINING_FIELD]) == (2, 2)
    assert capsys.readouterr().err.splitlines() == [f"Warning: the self-check {warning}"]
    assert run.exec_status == "success"


def test_failing_git_is_logged_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repair_turn: RepairTurnFake, capsys: pytest.CaptureFixture[str]
) -> None:
    def failing_git(args: list[str]) -> str:
        raise subprocess.CalledProcessError(128, ["git", *args], stderr="fatal: not a git repository")

    monkeypatch.setattr(self_check, "_entrypoint_git_runner", lambda repo_dir: failing_git)
    run = SimpleNamespace(
        repo_dir=str(tmp_path),
        plan_tip="a" * 40,
        intent_data={"goal": "Add `test_refuses_a_blank_rule`.", "constraints": _naming(SLEEPING_TOKEN)},
        exec_status="success",
    )

    fields = self_check.run_self_check(run)

    assert repair_turn.prompts == []
    assert (fields[self_check.HITS_FOUND_FIELD], fields[self_check.HITS_REMAINING_FIELD]) == (0, 0)
    warnings = capsys.readouterr().err.splitlines()
    assert [warning.split(" could not run ")[0] for warning in warnings] == [
        "Warning: the self-check step 'change set'",
        "Warning: the self-check step 'named test'",
    ]
    assert all("CalledProcessError" in warning for warning in warnings)
    assert run.exec_status == "success"
