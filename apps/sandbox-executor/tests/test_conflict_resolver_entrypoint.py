from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.agent_runner import CONFLICT_RESOLVER_ROLE, HOST_WORKTREE_ROLES
from sandbox_executor.entrypoint import conflict_resolver, conflict_resolver_verify
from sandbox_executor.entrypoint.conflict_resolver import DECISION_PATH, TEMPLATE_PATH, ResolverInput
from sandbox_executor.last_test_run import FailedTests, forget_test_runs, last_failed_tests, ran_tests
from sandbox_executor.test_slots import SLOT_DIR_NAME

from tests.process_helpers import checked_git

REPO_ROOT = Path(__file__).resolve().parents[3]
DISPATCHER = Path(__file__).resolve().parent.parent / "entrypoint" / "role_dispatcher.sh"
GIT_WRITES = {"add", "commit", "merge", "checkout", "reset", "stash", "rebase", "push", "rm", "restore", "switch"}
MARKED = "<<<<<<< HEAD\nours = 1\n=======\ntheirs = 2\n>>>>>>> target\n"
RESOLVED_SOURCE = "ours = 1\ntheirs = 2\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    checked_git(root, "init", "-q", "-b", "main")
    checked_git(root, "config", "user.email", "t@example.com")
    checked_git(root, "config", "user.name", "T")
    (root / TEMPLATE_PATH).parent.mkdir(parents=True)
    shutil.copy(REPO_ROOT / TEMPLATE_PATH, root / TEMPLATE_PATH)
    (root / "a.py").write_text("base = 0\n", encoding="utf-8")
    (root / "other.py").write_text("other = 0\n", encoding="utf-8")
    checked_git(root, "add", "-A")
    checked_git(root, "commit", "-qm", "base")
    (root / "a.py").write_text(MARKED, encoding="utf-8")
    return root


@pytest.fixture
def request_input(repo: Path) -> ResolverInput:
    base = checked_git(repo, "rev-parse", "HEAD")
    return ResolverInput(("a.py",), base, "HEAD", "HEAD", "origin/main", {"intent_id": "I-1"}, "", "claude-haiku-4-5")


class Harness:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.calls: list[list[str]] = []
        self.uv: dict[str, subprocess.CompletedProcess[str]] = {}
        self.turn_code = 0
        self.turn_edit = None
        self.prompts: list[str] = []

    def run_cmd(self, args, cwd, env=None):
        self.calls.append(list(args))
        if args[0] == "uv":
            return self.uv.get(args[-1], subprocess.CompletedProcess(args, 0, "", ""))
        return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, check=False)

    def build_command(self, prompt, model):
        self.prompts.append(prompt)
        return ["fake-agent", model]

    def run_turn(self, cmd, **kwargs):
        if self.turn_edit:
            self.turn_edit(self.repo)
        return SimpleNamespace(returncode=self.turn_code, stdout="agent out", stderr="", breach=None)

    def uv_calls(self) -> list[str]:
        return [call[-1] for call in self.calls if call[0] == "uv"]


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, repo: Path) -> Iterator[Harness]:
    forget_test_runs()
    fake = Harness(repo)
    monkeypatch.setattr(conflict_resolver_verify, "run_cmd", fake.run_cmd)
    monkeypatch.setattr(conflict_resolver, "run_cmd", fake.run_cmd)
    monkeypatch.setattr(conflict_resolver, "get_runner", lambda name: fake)
    monkeypatch.setattr(conflict_resolver, "run_turn", fake.run_turn)
    yield fake
    forget_test_runs()


def test_prompt_lists_only_the_conflict_paths_and_renders_every_placeholder(harness, repo, request_input):
    prompt = conflict_resolver.build_prompt(str(repo), request_input, "/tmp/decision.txt")
    assert "- `a.py`" in prompt and "### `a.py`" in prompt
    assert "other.py" not in prompt
    assert "ours = 1" in prompt and "/tmp/decision.txt" in prompt and '"intent_id": "I-1"' in prompt
    assert "{conflict_files}" not in prompt and "{ours_diff}" not in prompt and "{plan_content}" not in prompt


@pytest.mark.parametrize(
    "plan_text",
    [
        "# Plan\n\n1. Add the flag to src/a.py and then run uv run task test.\n",
        "# Plan\n\n1. Add --full-execute-tests so users can opt into the full test suite.\n",
        "# Plan\n\n1. Make the review stage never run the full suite when the selection is empty.\n",
        "# Plan\n\n1. Run all tests\n",
    ],
)
@pytest.mark.parametrize("targeted_tests", [False, True])
def test_conflict_resolver_prompt_passes_plan_content_byte_for_byte_unchanged(
    harness, repo, request_input, plan_text: str, targeted_tests: bool
):
    plan = repo / "plans" / "P-1.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(plan_text, encoding="utf-8")
    request = ResolverInput(
        request_input.paths,
        request_input.merge_base,
        request_input.ours_sha,
        request_input.theirs_sha,
        request_input.target_ref,
        request_input.intent,
        "plans/P-1.md",
        request_input.tier,
        targeted_tests=targeted_tests,
    )

    prompt = conflict_resolver.build_prompt(str(repo), request, "/tmp/decision.txt")

    assert "{test_verification_step}" not in prompt
    assert prompt.endswith(f"## The plan of the flow branch\n\n{plan_text}\n")
    if targeted_tests:
        assert prompt.lower().count("full suite is not run") == 1


def test_cannot_decide_skips_lint_and_tests(harness, repo, request_input):
    harness.turn_edit = lambda root: (root / DECISION_PATH).write_text("CANNOT_DECIDE: both rename x", "utf-8")
    verdict = conflict_resolver.resolve(str(repo), request_input, "claude-agent", "claude-haiku-4-5")
    assert verdict.verdict == "cannot_decide"
    assert verdict.reason == "both rename x"
    assert harness.uv_calls() == []


def test_lint_failure_stops_before_tests(harness, repo, request_input):
    harness.turn_edit = lambda root: (root / "a.py").write_text(RESOLVED_SOURCE, "utf-8")
    harness.uv["lint"] = subprocess.CompletedProcess(["uv"], 1, "E501 line too long", "")
    verdict = conflict_resolver.resolve(str(repo), request_input, "claude-agent", "claude-haiku-4-5")
    assert verdict.verdict == "lint_failed" and verdict.lint_exit == 1
    assert harness.uv_calls() == ["lint"]


def test_test_failure_records_the_failing_test_ids(harness, repo, request_input):
    harness.turn_edit = lambda root: (root / "a.py").write_text(RESOLVED_SOURCE, "utf-8")
    output = "FAILED tests/test_a.py::test_one - assert 1 == 2\n1 failed, 3 passed in 0.5s"
    harness.uv["test"] = subprocess.CompletedProcess(["uv"], 1, output, "")
    verdict = conflict_resolver.resolve(str(repo), request_input, "claude-agent", "claude-haiku-4-5")
    assert verdict.verdict == "tests_failed"
    assert verdict.failing_tests == ["tests/test_a.py::test_one"]
    assert harness.uv_calls() == ["lint", "test"]


def test_success_writes_a_resolved_result_and_issues_no_git_write(harness, repo, request_input, tmp_path):
    harness.turn_edit = lambda root: (root / "a.py").write_text(RESOLVED_SOURCE, "utf-8")
    result_file = tmp_path / "result.json"
    payload = {"paths": ["a.py"], "merge_base": request_input.merge_base, "tier": "claude-haiku-4-5"}
    result_file.write_text(json.dumps(payload), encoding="utf-8")
    argv = [str(result_file), "claude-agent", "claude-haiku-4-5", "--result-file", str(result_file)]
    assert conflict_resolver.main([*argv, "--workspace", str(repo)]) == 0
    result = json.loads(result_file.read_text(encoding="utf-8"))
    assert result["verdict"] == "resolved" and result["lint_exit"] == 0 and result["test_exit"] == 0
    git_subcommands = {call[3] for call in harness.calls if call[0] == "git"}
    assert git_subcommands and not git_subcommands & GIT_WRITES
    assert checked_git(repo, "status", "--porcelain", "--untracked-files=no") == "M a.py"


def test_agent_failure_gives_agent_failed_without_verification(harness, repo, request_input):
    harness.turn_code = 2
    verdict = conflict_resolver.resolve(str(repo), request_input, "claude-agent", "claude-haiku-4-5")
    assert verdict.verdict == "agent_failed" and "exited with code 2" in verdict.reason
    assert verdict.output_tail == "agent out"
    assert harness.uv_calls() == []


def test_unreadable_input_writes_an_agent_failed_result(harness, tmp_path, repo):
    result_file = tmp_path / "result.json"
    result_file.write_text("{}", encoding="utf-8")
    argv = [str(result_file), "claude-agent", "m", "--result-file", str(result_file), "--workspace", str(repo)]
    assert conflict_resolver.main(argv) == 0
    assert json.loads(result_file.read_text(encoding="utf-8"))["verdict"] == "agent_failed"
    assert harness.prompts == []


def test_role_mounts_the_host_worktree_and_the_dispatcher_routes_it():
    assert CONFLICT_RESOLVER_ROLE == "conflict-resolver"
    assert CONFLICT_RESOLVER_ROLE in HOST_WORKTREE_ROLES
    script = DISPATCHER.read_text(encoding="utf-8")
    assert "conflict-resolver)\n        exec python3 -m sandbox_executor.entrypoint.conflict_resolver" in script


def _slots_in(repo: Path) -> list[str]:
    root = repo / ".git" / SLOT_DIR_NAME
    return sorted(os.listdir(root)) if root.exists() else []


def test_verify_resolution_holds_slot_for_tests_and_releases_it(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")
    slots_by_step: dict[str, list[str]] = {}

    def fake_run_cmd(args: list[str], cwd: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        slots_by_step[args[-1]] = _slots_in(Path(cwd))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(conflict_resolver_verify, "run_cmd", fake_run_cmd)
    verdict = conflict_resolver_verify.verify_resolution(str(repo), str(repo / DECISION_PATH))

    assert verdict.verdict == "resolved"
    assert slots_by_step == {"lint": [], "test": ["slot-0"]}
    assert _slots_in(repo) == []


def test_verify_resolution_releases_slot_on_error_and_skips_on_lint_failure(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOLON_TEST_SLOTS", "2")

    monkeypatch.setattr(
        conflict_resolver_verify,
        "run_cmd",
        lambda args, cwd, env=None: subprocess.CompletedProcess(args, 1, "lint error", ""),
    )
    verdict = conflict_resolver_verify.verify_resolution(str(repo), str(repo / DECISION_PATH))
    assert verdict.verdict == "lint_failed"
    assert not (repo / ".git" / SLOT_DIR_NAME).exists()

    slots_during_test: list[list[str]] = []

    def exploding_test(
        args: list[str], cwd: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        if args[-1] == "test":
            slots_during_test.append(_slots_in(Path(cwd)))
            raise RuntimeError("boom")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(conflict_resolver_verify, "run_cmd", exploding_test)
    with pytest.raises(RuntimeError, match="boom"):
        conflict_resolver_verify.verify_resolution(str(repo), str(repo / DECISION_PATH))
    assert slots_during_test == [["slot-0"]]
    assert _slots_in(repo) == []


def _scripted_clock(monkeypatch: pytest.MonkeyPatch, *readings: float) -> list[float]:
    unread = list(readings)
    monkeypatch.setattr(conflict_resolver_verify, "time", SimpleNamespace(monotonic=lambda: unread.pop(0)))
    return unread


@pytest.mark.parametrize(
    ("targeted_paths", "test_exit", "expected"),
    [
        (None, 0, ("resolved", "full")),
        (None, 1, ("tests_failed", "full")),
        (("a.py",), 0, ("resolved", "targeted")),
        (("a.py",), 1, ("tests_failed", "targeted")),
        (("a.py",), 5, ("resolved", "targeted")),
    ],
)
def test_verification_times_the_test_command_alone_and_names_its_mode(
    harness, monkeypatch, targeted_paths, test_exit, expected
):
    monkeypatch.setattr(conflict_resolver_verify, "select_targeted_tests", lambda *_paths: ["tests/test_a.py"])
    exited = subprocess.CompletedProcess(["uv"], test_exit, "", "")
    harness.uv["test"] = harness.uv["tests/test_a.py"] = exited
    unread = _scripted_clock(monkeypatch, 50.0, 53.4567, 99.0)
    decision_file = str(harness.repo / DECISION_PATH)

    verdict = conflict_resolver_verify.verify_resolution(str(harness.repo), decision_file, targeted_paths)

    assert (verdict.verdict, verdict.test_mode, verdict.test_seconds) == (*expected, 3.457)
    assert unread == [99.0]
    assert harness.uv_calls()[0] == "lint" and len(harness.uv_calls()) == 2


@pytest.mark.parametrize("targeted_paths", [None, ("a.py",)])
def test_a_lint_failure_names_no_mode_and_no_seconds_and_never_reads_the_clock(
    harness, repo, monkeypatch, targeted_paths
):
    harness.uv["lint"] = subprocess.CompletedProcess(["uv"], 1, "E501 line too long", "")
    unread = _scripted_clock(monkeypatch, 50.0)

    verdict = conflict_resolver_verify.verify_resolution(str(repo), str(repo / DECISION_PATH), targeted_paths)

    assert verdict.verdict == "lint_failed" and unread == [50.0]
    assert (asdict(verdict)["test_mode"], asdict(verdict)["test_seconds"]) == ("", None)


def test_the_result_file_holds_the_mode_and_the_seconds_of_the_verification_run(
    harness, repo, request_input, tmp_path, monkeypatch
):
    harness.turn_edit = lambda root: (root / "a.py").write_text(RESOLVED_SOURCE, "utf-8")
    _scripted_clock(monkeypatch, 10.0, 12.5)
    result_file = tmp_path / "result.json"
    payload = {"paths": ["a.py"], "merge_base": request_input.merge_base, "tier": "claude-haiku-4-5"}
    result_file.write_text(json.dumps(payload), encoding="utf-8")
    argv = [str(result_file), "claude-agent", "claude-haiku-4-5", "--result-file", str(result_file)]

    assert conflict_resolver.main([*argv, "--workspace", str(repo)]) == 0

    result = json.loads(result_file.read_text(encoding="utf-8"))
    assert (result["verdict"], result["test_mode"], result["test_seconds"]) == ("resolved", "full", 2.5)


CONFLICT_TEST = "tests/test_a.py"
CONFLICT_ID = f"{CONFLICT_TEST}::test_one"


@pytest.mark.parametrize("targeted_paths", [None, ("a.py",)], ids=["full", "targeted"])
def test_a_verification_run_records_its_failed_tests_and_a_pass_of_the_same_run_clears_them(
    harness, monkeypatch, targeted_paths
):
    monkeypatch.setattr(conflict_resolver_verify, "select_targeted_tests", lambda *_paths: [CONFLICT_TEST])
    decision_file = str(harness.repo / DECISION_PATH)
    output = f"FAILED {CONFLICT_ID} - assert 1 == 2\n1 failed in 0.5s"
    harness.uv["test"] = harness.uv[CONFLICT_TEST] = subprocess.CompletedProcess(["uv"], 1, output, "")

    failed = conflict_resolver_verify.verify_resolution(str(harness.repo), decision_file, targeted_paths)

    assert failed.verdict == "tests_failed"
    assert last_failed_tests() == FailedTests((CONFLICT_ID,))
    harness.uv.clear()
    conflict_resolver_verify.verify_resolution(str(harness.repo), decision_file, targeted_paths)
    assert ran_tests() and last_failed_tests() is None


@pytest.mark.parametrize("selected", [[], [CONFLICT_TEST]], ids=["empty_selection", "nothing_collected"])
def test_a_targeted_verification_without_a_test_records_nothing(harness, monkeypatch, selected):
    monkeypatch.setattr(conflict_resolver_verify, "select_targeted_tests", lambda *_paths: selected)
    harness.uv[CONFLICT_TEST] = subprocess.CompletedProcess(["uv"], 5, "no tests ran", "")

    verdict = conflict_resolver_verify.verify_resolution(
        str(harness.repo), str(harness.repo / DECISION_PATH), ("a.py",)
    )

    assert verdict.verdict == "resolved" and not ran_tests()
