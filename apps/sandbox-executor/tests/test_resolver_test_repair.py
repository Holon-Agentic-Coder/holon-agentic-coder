from __future__ import annotations

import argparse
import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import (
    resolver_test_failure,
    review_loop,
    review_loop_resolver,
    review_loop_test_repair,
)
from sandbox_executor.entrypoint.review_loop_resolver import ResolverTurnError
from sandbox_executor.entrypoint.review_loop_test_repair import MAX_TEST_REPAIR_TURNS
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS
from sandbox_executor.quota_park import PAYLOAD_KEY as QUOTA_PARK_KEY
from sandbox_executor.quota_park import QuotaStop

BRANCH = "feature"
FAILING = "tests/test_app.py::test_value"
APPLIED = {"id": "R1-F1", "disposition": "applied", "rejection_reason": None}
SECOND_APPLIED = {**APPLIED, "id": "R1-F2"}
FINDINGS = [
    {"id": "R1-F1", "severity": "important", "path": "app.py", "line": 1, "summary": "prints bug"},
    {"id": "R1-F2", "severity": "nit", "path": "app.py", "line": 1, "summary": "rename it"},
]

Turn = Callable[[Path], list[dict[str, Any]]]


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
    return subprocess.run(
        ["git", *identity, *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def edits(content: str, *dispositions: dict[str, Any], name: str = "app.py") -> Turn:
    def turn(repo: Path) -> list[dict[str, Any]]:
        (repo / name).write_text(content, encoding="utf-8")
        return list(dispositions or (APPLIED, SECOND_APPLIED))

    return turn


def crashes(_repo: Path) -> list[dict[str, Any]]:
    raise RuntimeError("agent crashed")


@dataclass
class Resolver:
    root: Path
    monkeypatch: pytest.MonkeyPatch
    turns: list[Turn] = field(default_factory=list)
    prompts: list[str] = field(default_factory=list)
    test_commands: list[list[str]] = field(default_factory=list)
    failure_line: str = f"FAILED {FAILING} - TypeError: stub takes 1 argument"

    def __post_init__(self) -> None:
        self.origin, self.repo = self.root / "origin.git", self.root / "repo"
        for location, options in ((self.origin, ["--bare"]), (self.repo, [])):
            subprocess.run(["git", "init", "-q", *options, "-b", BRANCH, str(location)], check=True)
        (self.repo / ".gitignore").write_text(".holon/\n", encoding="utf-8")
        (self.repo / "app.py").write_text("bug\n", encoding="utf-8")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_app.py").write_text("import app\n", encoding="utf-8")
        _git(self.repo, "add", ".gitignore", "app.py", "tests/test_app.py")
        _git(self.repo, "commit", "-q", "-m", "initial")
        _git(self.repo, "remote", "add", "origin", str(self.origin))
        _git(self.repo, "push", "-q", "origin", BRANCH)
        self.base = _git(self.repo, "rev-parse", "HEAD")
        self.real_run = review_loop.run_cmd
        self.monkeypatch.setattr(review_loop, "run_cmd", self._run)
        self.monkeypatch.setattr(review_loop, "_run_resolver_agent", self._agent)

    def _run(self, args: list[str], *positional: Any, **options: Any) -> subprocess.CompletedProcess[str]:
        if args[0] != "uv":
            return self.real_run(args, *positional, **options)
        content = (self.repo / "app.py").read_text(encoding="utf-8")
        if args[-1] == "lint":
            return subprocess.CompletedProcess(args, int("unformatted" in content), "app.py is unformatted", "")
        self.test_commands.append(args)
        if "breaks" in content:
            return subprocess.CompletedProcess(args, 1, f"{self.failure_line}\n1 failed, 2 passed in 0.1s", "")
        return subprocess.CompletedProcess(args, 0, "3 passed in 0.1s", "")

    def _agent(self, _repo: str, _agent: str, _model: str, prompt: str, *_rest: Any) -> list[dict[str, Any]]:
        self.prompts.append(prompt)
        return self.turns[len(self.prompts) - 1](self.repo)

    def run(self, *turns: Turn, touch_set: list[str] | None = None) -> dict[str, Any]:
        self.turns = list(turns)
        result_file = self.root / "review_result.json"
        payload = {"iteration": 1, "findings": FINDINGS, **({"touch_set": touch_set} if touch_set else {})}
        result_file.write_text(json.dumps(payload), encoding="utf-8")
        args = argparse.Namespace(
            findings_file=str(result_file),
            result_file=str(result_file),
            iteration=1,
            dry_run=False,
            target=BRANCH,
            json=False,
            targeted_review_tests=True,
        )
        with pytest.raises(SystemExit) as stopped:
            review_loop._run_resolver_mode(args, str(self.repo), BRANCH, "fake-agent", "fake-model")
        outcome = json.loads(result_file.read_text(encoding="utf-8"))
        assert stopped.value.code == outcome["exit_code"]
        return outcome

    def assert_nothing_committed(self) -> None:
        assert _git(self.repo, "rev-parse", "HEAD") == self.base
        assert _git(self.repo, "diff", "--cached", "--name-only") == ""


def _no_diagnosis(_repo_dir: str, _run_selection: Any = None) -> Any:
    raise RuntimeError("no diagnosis in this test")


@pytest.fixture
def resolver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Resolver:
    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", _no_diagnosis)
    RESOLVER_PRE_PUSH_RUNS.clear()
    return Resolver(tmp_path, monkeypatch)


def test_a_second_fix_that_passes_is_committed_after_the_first_broke_a_test(resolver: Resolver, capsys) -> None:
    outcome = resolver.run(edits("fixed, breaks\n"), edits("fixed\n"))

    assert (outcome["exit_code"], outcome["error"], outcome["tests_passed"]) == (0, None, True)
    assert outcome["head_sha"] == _git(resolver.repo, "rev-parse", "HEAD") != resolver.base
    assert _git(resolver.repo, "show", "HEAD:app.py") == "fixed"
    assert _git(resolver.repo, "rev-list", "--count", f"{resolver.base}..HEAD") == "1"
    assert FAILING not in resolver.prompts[0]
    assert resolver.prompts[1].startswith(resolver.prompts[0])
    assert f"- `{FAILING}`" in resolver.prompts[1]
    assert "TypeError: stub takes 1 argument" in resolver.prompts[1]
    assert not any(entry.get("refused_failures") for entry in outcome.get("test_runs", []))
    assert f"repair turn 1 of {MAX_TEST_REPAIR_TURNS}" in capsys.readouterr().err


def test_a_first_fix_that_passes_takes_no_repair_turn(resolver: Resolver) -> None:
    assert resolver.run(edits("fixed\n"))["error"] is None
    assert len(resolver.prompts) == 1


def test_the_last_failing_turn_stops_with_the_failing_names_and_commits_nothing(resolver: Resolver) -> None:
    outcome = resolver.run(*[edits(f"breaks {turn}\n") for turn in range(MAX_TEST_REPAIR_TURNS + 3)])

    assert len(resolver.prompts) == MAX_TEST_REPAIR_TURNS + 1
    assert outcome["exit_code"] == 1
    assert outcome["error"].startswith("Resolver pre-push test failed (")
    assert FAILING in outcome["error"]
    assert outcome["failed_tests"] == [FAILING]
    resolver.assert_nothing_committed()


@pytest.mark.parametrize(("seconds_per_turn", "turns_taken"), [(100.0, 1), (99.0, 2), (50.0, 2), (10.0, 3)])
def test_no_repair_turn_starts_once_the_review_iteration_budget_is_used_up(
    resolver: Resolver, monkeypatch: pytest.MonkeyPatch, seconds_per_turn: float, turns_taken: int
) -> None:
    monkeypatch.delenv("HOLON_STAGE_BUDGET_SECONDS", raising=False)
    monkeypatch.setenv("HOLON_STAGE_BUDGET_REVIEW_ITERATION_MINUTES", str(100 / 60))
    monkeypatch.setattr(review_loop_test_repair, "_clock", lambda: len(resolver.prompts) * seconds_per_turn)

    outcome = resolver.run(*[edits("breaks\n")] * 3)

    assert len(resolver.prompts) == turns_taken
    assert outcome["exit_code"] == 1
    assert FAILING in outcome["error"]
    assert ("not started: review stage budget of 100 s exceeded" in outcome["error"]) == (turns_taken < 3)
    resolver.assert_nothing_committed()


def test_a_running_repair_turn_is_stopped_when_the_review_iteration_budget_ends(
    resolver: Resolver, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]

    class SlowRunner:
        def build_command(self, _prompt: str, _model: str) -> list[str]:
            now[0] = 100.0
            return ["sleep", "5"]

    def slow(repo: Path) -> list[dict[str, Any]]:
        review_loop_resolver.run_budgeted_turn(str(repo), "fake-agent", "fake-model", "prompt")
        return [APPLIED]

    monkeypatch.delenv("HOLON_STAGE_BUDGET_SECONDS", raising=False)
    monkeypatch.setenv("HOLON_STAGE_BUDGET_REVIEW_ITERATION_MINUTES", str(100 / 60))
    monkeypatch.setattr(review_loop_test_repair, "_clock", lambda: now[0])
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_args, **_options: SlowRunner())

    outcome = resolver.run(edits("breaks\n"), slow)

    assert "Repair turn 1 failed: " in outcome["error"]
    assert "stage budget of 100 s exceeded" in outcome["error"]
    assert FAILING in outcome["error"]
    resolver.assert_nothing_committed()


def test_a_repair_turn_that_crashes_keeps_the_test_failure_in_the_error(resolver: Resolver) -> None:
    outcome = resolver.run(edits("breaks\n"), crashes)

    assert outcome["exit_code"] == 1
    assert FAILING in outcome["error"]
    assert "Repair turn 1 failed: " in outcome["error"]
    assert "agent crashed" in outcome["error"]
    resolver.assert_nothing_committed()


@pytest.mark.usefixtures("isolated_cooldown_and_discovery")
def test_a_repair_turn_that_meets_an_account_limit_parks_and_keeps_the_failing_name(resolver: Resolver) -> None:
    def limited(_repo: Path) -> list[dict[str, Any]]:
        raise ResolverTurnError("session limit", quota_stop=QuotaStop(account_wide=True))

    outcome = resolver.run(edits("breaks\n"), limited)

    assert outcome.get(QUOTA_PARK_KEY), outcome["error"]
    assert FAILING in outcome["error"]
    assert len(resolver.prompts) == 2
    resolver.assert_nothing_committed()


def test_a_repair_that_breaks_the_lint_gets_the_remaining_turn(resolver: Resolver) -> None:
    outcome = resolver.run(edits("breaks\n"), edits("unformatted\n"), edits("fixed\n"))

    assert outcome["error"] is None
    assert "Resolver pre-push lint failed" in resolver.prompts[2]


def test_a_repair_that_ends_with_a_lint_failure_still_names_the_failing_test(resolver: Resolver) -> None:
    outcome = resolver.run(edits("breaks\n"), *[edits("unformatted\n")] * MAX_TEST_REPAIR_TURNS)

    assert outcome["error"].startswith("Resolver pre-push lint failed")
    assert FAILING in outcome["error"]
    resolver.assert_nothing_committed()


@pytest.mark.parametrize("first", ["unformatted\n", "breaks\n"], ids=["lint", "no-test-named"])
def test_a_first_failure_without_a_failing_test_takes_no_repair_turn(resolver: Resolver, first: str) -> None:
    resolver.failure_line = "the test run timed out"

    outcome = resolver.run(edits(first), edits("fixed\n"))

    assert outcome["exit_code"] == 1
    assert len(resolver.prompts) == 1
    resolver.assert_nothing_committed()


def test_a_repair_outside_the_touch_set_is_refused(resolver: Resolver) -> None:
    outcome = resolver.run(edits("breaks\n"), edits("x\n", name="other.py"), touch_set=["app.py"])

    assert "other.py" in outcome["error"]
    assert FAILING in outcome["error"]
    resolver.assert_nothing_committed()


def test_the_later_answer_wins_and_an_unmentioned_finding_keeps_its_first_answer(resolver: Resolver) -> None:
    rejected = {
        "id": "R1-F2",
        "disposition": "rejected",
        "rejection_reason": "inaccurate",
        "evidence": "app.py:1",
    }

    outcome = resolver.run(edits("breaks\n"), edits("fixed\n", rejected))

    assert {row["id"]: row["disposition"] for row in outcome["dispositions"]} == {
        "R1-F1": "applied",
        "R1-F2": "rejected",
    }


def test_the_failing_test_file_stays_selected_when_the_repair_takes_the_change_back(resolver: Resolver) -> None:
    resolver.failure_line = "FAILED tests/test_far.py::test_far - assert 0"
    (resolver.repo / "tests" / "test_far.py").write_text("def test_far(): ...\n", encoding="utf-8")
    _git(resolver.repo, "add", "tests/test_far.py")
    _git(resolver.repo, "commit", "-q", "-m", "far test")

    resolver.run(edits("breaks\n"), edits("fixed\n"))

    assert "tests/test_far.py" not in resolver.test_commands[0]
    assert "tests/test_far.py" in resolver.test_commands[-1]
