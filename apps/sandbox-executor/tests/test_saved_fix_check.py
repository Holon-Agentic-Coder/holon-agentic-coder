from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.agent_runner import HOST_WORKTREE_ROLES, REVIEW_LOOP_ROLE, SAVED_FIX_CHECK_ROLE
from sandbox_executor.entrypoint import resolver_test_failure, review_loop, saved_fix_check
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS
from sandbox_executor.flow.review.git_identity import REVIEW_GIT_ENV
from sandbox_executor.last_test_run import forget_test_runs
from sandbox_executor.launcher import role_dispatch
from sandbox_executor.module_budget_guard import ALLOW_MODULE_BUDGET_CHANGE_ENV, MODULE_BUDGET_CHANGE_FIELD
from sandbox_executor.resolver_result import RESOLVER_RESULT_MARKER, read_container_resolver_result
from sandbox_executor.saved_fix_handover import handover_waits, write_handover

from tests.git_global_isolation import isolate_git_global_config
from tests.process_helpers import checked_git
from tests.test_container_resource_limits import _volume_mounts, recorded_docker_runs

__all__ = ["recorded_docker_runs"]

DISPATCHER = Path(__file__).resolve().parent.parent / "entrypoint" / "role_dispatcher.sh"
BRANCH = "I-1-saved-fix/P-1/E-1/_"
ITERATION = 3
FAILING = "tests/test_widget.py::test_value"
FAILED_TESTS = f"FAILED {FAILING} - TypeError: stub\n1 failed in 0.1s"
UNIT_MARKERS = ["-m", "not integration_test and not stress"]
FULL_SUITE = ["uv", "run", "task", "test"]
TARGETED_RUN = ["uv", "run", "pytest", *UNIT_MARKERS, "tests/test_widget.py"]
COMMIT_COUNT = ("rev-list", "--count", "HEAD")
UNCOMMITTED = ("status", "--porcelain", "--untracked-files=all")
INTENT_ROW = {"intent_id": "I-1", "branch": "I-1-saved-fix", MODULE_BUDGET_CHANGE_FIELD: "split is not possible"}


@pytest.fixture(autouse=True)
def _no_leaked_test_runs(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(ALLOW_MODULE_BUDGET_CHANGE_ENV, raising=False)
    RESOLVER_PRE_PUSH_RUNS.clear()
    forget_test_runs()
    yield
    RESOLVER_PRE_PUSH_RUNS.clear()
    forget_test_runs()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    isolate_git_global_config(monkeypatch, tmp_path / "git-global")
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    checked_git(root, "init", "-q", "-b", BRANCH)
    checked_git(root, "config", "user.email", "host@example.com")
    checked_git(root, "config", "user.name", "Host")
    (root / ".gitignore").write_text(".holon/\n", encoding="utf-8")
    (root / "pkg" / "widget.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "tests" / "test_widget.py").write_text("import pkg.widget\n", encoding="utf-8")
    checked_git(root, "add", "-A")
    checked_git(root, "commit", "-qm", "base")
    return root


def _apply_saved_fix(repo: Path) -> None:
    (repo / "pkg" / "widget.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "pkg" / "added.py").write_text("ADDED = 1\n", encoding="utf-8")


class Checks:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.uv: dict[str, subprocess.CompletedProcess[str]] = {}
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str]] = []
        self.real_run = review_loop.run_cmd
        monkeypatch.setattr(review_loop, "run_cmd", self._run)
        monkeypatch.setattr(review_loop, "_run_resolver_agent", self._no_agent)
        monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", self._no_diagnosis)

    def _no_agent(self, *_args: Any) -> Any:
        raise AssertionError("the saved fix check starts no agent")

    def _no_diagnosis(self, *_args: Any) -> Any:
        raise RuntimeError("no diagnosis in this test")

    def _run(self, args: list[str], *positional: Any, **options: Any) -> subprocess.CompletedProcess[str]:
        if args[0] != "uv":
            return self.real_run(args, *positional, **options)
        self.calls.append(list(args))
        self.envs.append(dict(options.get("env") or {}))
        kind = "lint" if args[-1] == "lint" else "test"
        return self.uv.get(kind, subprocess.CompletedProcess(args, 0, "1 passed in 0.1s", ""))


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> Checks:
    # why: without remote CI the full mode runs the complete test command, so the two modes differ in the command.
    monkeypatch.setenv("HOLON_DISABLE_REMOTE_CI", "1")
    return Checks(monkeypatch)


def _run_check(repo: Path, *extra: str, touch_set: list[str] | None = None) -> tuple[int, dict[str, Any]]:
    result_file = repo.parent / "result.json"
    payload: dict[str, Any] = {"iteration": ITERATION, "head_branch": BRANCH, "findings": []}
    if touch_set is not None:
        payload["touch_set"] = touch_set
    result_file.write_text(json.dumps(payload), encoding="utf-8")
    transport = [f"--findings-file={result_file}", f"--result-file={result_file}"]
    argv = [BRANCH, "claude-agent", "some-model", f"--iteration={ITERATION}", *transport, *extra]
    with pytest.raises(SystemExit) as stopped:
        saved_fix_check.main([*argv, "--target-worktree", str(repo)])
    return int(stopped.value.code or 0), json.loads(result_file.read_text(encoding="utf-8"))


def test_a_passing_fix_becomes_one_commit_with_the_resolver_marker(repo: Path, checks: Checks) -> None:
    base = checked_git(repo, "rev-parse", "HEAD")
    _apply_saved_fix(repo)

    code, result = _run_check(repo)

    head = checked_git(repo, "rev-parse", "HEAD")
    assert code == 0 and result["exit_code"] == 0 and result["error"] is None
    assert result[RESOLVER_RESULT_MARKER] is True
    assert (result["lint_passed"], result["tests_passed"]) == (True, True)
    assert head != base and result["head_sha"] == head
    assert checked_git(repo, "rev-parse", "HEAD~1") == base
    assert int(checked_git(repo, *COMMIT_COUNT)) == 2 and checked_git(repo, *UNCOMMITTED) == ""
    assert checked_git(repo, "show", "--name-only", "--format=", "HEAD").splitlines() == [
        "pkg/added.py",
        "pkg/widget.py",
    ]
    [disposition] = result["dispositions"]
    assert disposition["id"] == saved_fix_check.SAVED_FIX_FINDING_ID == "saved-resolver-fix"
    assert (disposition["disposition"], disposition["commit_sha"]) == ("applied", head)
    subject = checked_git(repo, "log", "-1", "--format=%s")
    assert subject == f"fix(review): resolve findings saved-resolver-fix (iteration {ITERATION})"


def test_the_host_reads_the_result_as_a_passed_resolver_pass(repo: Path, checks: Checks) -> None:
    base = checked_git(repo, "rev-parse", "HEAD")
    _apply_saved_fix(repo)

    code, result = _run_check(repo)

    parsed = read_container_resolver_result(result, code, base)
    assert parsed.error is None and parsed.lint_passed and parsed.tests_passed
    assert parsed.head_sha == checked_git(repo, "rev-parse", "HEAD") != base


def test_the_check_commits_a_passing_fix_with_the_review_identity(repo: Path, checks: Checks) -> None:
    _apply_saved_fix(repo)

    _run_check(repo)

    identity = checked_git(repo, "log", "-1", "--format=%an|%ae|%cn|%ce").split("|")
    assert identity == [
        REVIEW_GIT_ENV["GIT_AUTHOR_NAME"],
        REVIEW_GIT_ENV["GIT_AUTHOR_EMAIL"],
        REVIEW_GIT_ENV["GIT_COMMITTER_NAME"],
        REVIEW_GIT_ENV["GIT_COMMITTER_EMAIL"],
    ]
    assert checked_git(repo, "config", "user.name") == "Host"


def test_a_failing_lint_commits_nothing_and_runs_no_test(repo: Path, checks: Checks) -> None:
    _apply_saved_fix(repo)
    before = checked_git(repo, *UNCOMMITTED)
    checks.uv["lint"] = subprocess.CompletedProcess(["uv"], 1, "E501 line too long", "")

    code, result = _run_check(repo)

    assert code == 1 and result[RESOLVER_RESULT_MARKER] is True
    assert (result["lint_passed"], result["tests_passed"]) == (False, False)
    assert "lint" in result["error"] and "E501 line too long" in result["error"]
    assert [call[-1] for call in checks.calls] == ["lint"]
    assert int(checked_git(repo, *COMMIT_COUNT)) == 1 and checked_git(repo, *UNCOMMITTED) == before
    assert result["head_sha"] == checked_git(repo, "rev-parse", "HEAD")


def test_a_failing_test_is_named_in_the_result_and_nothing_is_committed(repo: Path, checks: Checks) -> None:
    _apply_saved_fix(repo)
    before = checked_git(repo, *UNCOMMITTED)
    checks.uv["test"] = subprocess.CompletedProcess(["uv"], 1, FAILED_TESTS, "")

    code, result = _run_check(repo)

    assert code == 1
    assert (result["lint_passed"], result["tests_passed"]) == (True, False)
    assert result["failed_tests"] == [FAILING]
    assert FAILING in result["error"]
    assert int(checked_git(repo, *COMMIT_COUNT)) == 1 and checked_git(repo, *UNCOMMITTED) == before
    parsed = read_container_resolver_result(result, code, result["head_sha"])
    assert parsed.failed_tests == (FAILING,) and parsed.error


def test_a_path_outside_the_touch_set_is_refused_before_any_check(repo: Path, checks: Checks) -> None:
    _apply_saved_fix(repo)
    before = checked_git(repo, *UNCOMMITTED)

    code, result = _run_check(repo, touch_set=["pkg/widget.py"])

    assert code == 1
    assert result["error"].startswith("touch_set_violation") and "pkg/added.py" in result["error"]
    assert checks.calls == []
    assert int(checked_git(repo, *COMMIT_COUNT)) == 1 and checked_git(repo, *UNCOMMITTED) == before


def test_a_fix_inside_the_touch_set_is_committed(repo: Path, checks: Checks) -> None:
    _apply_saved_fix(repo)

    code, result = _run_check(repo, touch_set=["pkg/widget.py", "pkg/added.py"])

    assert (code, result["error"]) == (0, None)
    assert int(checked_git(repo, *COMMIT_COUNT)) == 2


@pytest.mark.parametrize(
    ("flags", "expected_run", "expected_mode"),
    [((), FULL_SUITE, "full"), (("--targeted-review-tests",), TARGETED_RUN, "targeted")],
)
def test_the_test_command_follows_the_targeted_switch(
    repo: Path, checks: Checks, flags: tuple[str, ...], expected_run: list[str], expected_mode: str
) -> None:
    _apply_saved_fix(repo)

    code, result = _run_check(repo, *flags)

    assert code == 0
    assert checks.calls == [["uv", "run", "task", "lint"], expected_run]
    assert result["test_mode"] == expected_mode


def test_a_clean_worktree_is_refused_with_a_clear_error(repo: Path, checks: Checks) -> None:
    code, result = _run_check(repo)

    assert code == 1 and result[RESOLVER_RESULT_MARKER] is True
    assert result["error"] == saved_fix_check.NO_CHANGED_PATH_ERROR
    assert (result["lint_passed"], result["tests_passed"]) == (False, False)
    assert checks.calls == [] and int(checked_git(repo, *COMMIT_COUNT)) == 1


def test_the_lint_command_sees_the_module_budget_flag_of_the_intent(repo: Path, checks: Checks) -> None:
    ledger = repo / "holon-knowledge" / "ledger"
    ledger.mkdir(parents=True)
    (ledger / "intents.jsonl").write_text(json.dumps(INTENT_ROW) + "\n", encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-qm", "intent")
    _apply_saved_fix(repo)

    code, _result = _run_check(repo)

    assert code == 0
    assert [env.get(ALLOW_MODULE_BUDGET_CHANGE_ENV) for env in checks.envs] == ["1", "1"]


def test_the_lint_command_has_no_module_budget_flag_without_the_intent_field(
    repo: Path, checks: Checks, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ALLOW_MODULE_BUDGET_CHANGE_ENV, "1")
    _apply_saved_fix(repo)

    code, _result = _run_check(repo)

    assert code == 0
    assert [ALLOW_MODULE_BUDGET_CHANGE_ENV in env for env in checks.envs] == [False, False]


def test_no_file_of_the_rejected_folder_reaches_the_commit(repo: Path, checks: Checks) -> None:
    _apply_saved_fix(repo)
    patch = repo.parent / "saved.patch"
    patch.write_text(checked_git(repo, "diff", "HEAD", strip=False), encoding="utf-8")
    assert write_handover(str(repo), BRANCH, str(patch), [FAILING], "the tests failed")
    rejected = repo / ".holon" / "review" / "rejected"
    (rejected / "iter-2.patch").write_text("older attempt\n", encoding="utf-8")

    code, _result = _run_check(repo)

    assert code == 0
    tracked = checked_git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert "pkg/added.py" in tracked
    assert not [path for path in tracked if path.startswith(".holon")]
    assert handover_waits(str(repo))


def test_a_target_that_is_not_the_checked_out_branch_fails_the_preparation(repo: Path, checks: Checks) -> None:
    _apply_saved_fix(repo)
    result_file = repo.parent / "result.json"
    result_file.write_text("{}", encoding="utf-8")
    argv = ["another-branch", "claude-agent", "some-model", f"--result-file={result_file}"]

    with pytest.raises(SystemExit) as stopped:
        saved_fix_check.main([*argv, "--target-worktree", str(repo)])

    result = json.loads(result_file.read_text(encoding="utf-8"))
    assert stopped.value.code == 1
    assert RESOLVER_RESULT_MARKER not in result and "does not match target" in result["error"]
    parsed = read_container_resolver_result(result, 1, "base")
    assert parsed.error and not parsed.lint_passed
    assert checks.calls == [] and int(checked_git(repo, *COMMIT_COUNT)) == 1


def test_the_role_mounts_the_host_worktree_and_the_dispatcher_routes_it() -> None:
    assert SAVED_FIX_CHECK_ROLE == "saved-fix-check"
    assert SAVED_FIX_CHECK_ROLE in HOST_WORKTREE_ROLES
    script = DISPATCHER.read_text(encoding="utf-8")
    assert "saved-fix-check)\n        exec python3 -m sandbox_executor.entrypoint.saved_fix_check" in script


def test_the_role_is_launched_with_the_mounts_of_the_resolver_role(
    recorded_docker_runs: dict[str, Any], tmp_path: Path
) -> None:
    result_file = tmp_path / "result.json"
    result_file.write_text("{}", encoding="utf-8")
    mounts: dict[str, list[str]] = {}
    for role in (REVIEW_LOOP_ROLE, SAVED_FIX_CHECK_ROLE):
        recorded_docker_runs["runs"].clear()
        launch = {"target_worktree": "/work/flow-saved-fix", "result_file": str(result_file)}
        assert role_dispatch.dispatch_role_agent(role, "claude", "some-model", ["target"], **launch) == 0
        [docker_argv] = recorded_docker_runs["runs"]
        mounts[role] = _volume_mounts(docker_argv)

    assert mounts[SAVED_FIX_CHECK_ROLE] == mounts[REVIEW_LOOP_ROLE]
    assert "/work/flow-saved-fix:/home/holon/.holon-sandbox/workspace" in " ".join(mounts[SAVED_FIX_CHECK_ROLE])
    assert f"{result_file}:/tmp/review_result.json" in mounts[SAVED_FIX_CHECK_ROLE]
