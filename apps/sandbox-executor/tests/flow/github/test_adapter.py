from __future__ import annotations

import ast
import inspect
import json
import subprocess
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.github import adapter as adapter_module
from sandbox_executor.flow.github import adapter_runner
from sandbox_executor.flow.github.adapter import CI_CHECK_FIELDS, MERGEABILITY_FIELDS, GitHubAdapter, merge_argv
from sandbox_executor.flow.github.merge_message import MergeMessage

from tests.gh_write_guard import GhWriteBlockedError

TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
PROXY = {"HTTP_PROXY": "http://127.0.0.1:8080"}
gh_adapter = partial(GitHubAdapter, "/repo", proxy_env=PROXY, which=lambda _: "/usr/bin/gh")
MESSAGE = MergeMessage(subject="feat: x (#5)", body="Merges pull request #5.")


class RecordingRun:
    def __init__(self, *results: Any) -> None:
        self.results = list(results)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kwargs))
        result = self.results.pop(0) if self.results else (0, "", "")
        if isinstance(result, BaseException):
            raise result
        returncode, stdout, stderr = result
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def _assert_pr_call(call: tuple[list[str], dict[str, Any]], argv: list[str], timeout: float = 60) -> None:
    got_argv, kwargs = call
    assert got_argv == argv
    assert kwargs["cwd"] == "/repo"
    assert kwargs["timeout"] == timeout
    assert kwargs["capture_output"] is True and kwargs["text"] is True and kwargs["check"] is False
    assert kwargs["env"]["DOCKER_CLI_HINTS"] == "false"
    assert kwargs["env"]["HTTP_PROXY"] == PROXY["HTTP_PROXY"]


@pytest.mark.parametrize(
    ("call", "argv", "timeout"),
    [
        (
            lambda a: a.gh_result(["pr", "checks", "42", "--json", CI_CHECK_FIELDS], 12.5),
            ["gh", "pr", "checks", "42", "--json", "bucket,name,state,event,workflow,link"],
            12.5,
        ),
        (
            lambda a: a.gh_result(["pr", "view", "feat", "--json", MERGEABILITY_FIELDS]),
            ["gh", "pr", "view", "feat", "--json", "number,state,mergeable,mergeStateStatus,statusCheckRollup"],
            60,
        ),
        (
            lambda a: a.gh_result(["pr", "review", "42", "--approve", "--body", "R"]),
            ["gh", "pr", "review", "42", "--approve", "--body", "R"],
            60,
        ),
        (
            lambda a: a.gh_result(["pr", "comment", "42", "--body", "R"]),
            ["gh", "pr", "comment", "42", "--body", "R"],
            60,
        ),
        (lambda a: a.pr_view_number("feat"), ["gh", "pr", "view", "feat", "--json", "number,title,state"], 60),
    ],
)
def test_pr_methods_pin_argv_cwd_env_and_timeout(call, argv, timeout):
    run = RecordingRun()
    call(gh_adapter(run=run))
    assert len(run.calls) == 1
    _assert_pr_call(run.calls[0], argv, timeout)


def test_open_or_update_edits_an_existing_pr_with_only_the_given_fields():
    run = RecordingRun((0, json.dumps({"number": 99, "title": "Old"}), ""), (0, "ok", ""))
    action, number, result = gh_adapter(run=run).open_or_update("feat", "main", "New title", "")
    assert (action, number, result.ok) == ("edit", 99, True)
    _assert_pr_call(run.calls[1], ["gh", "pr", "edit", "feat", "--title", "New title"])


def test_open_or_update_creates_with_defaults_and_parses_the_pr_number():
    run = RecordingRun((1, "", "no pull requests found"), (0, "https://github.com/o/r/pull/123\n", ""))
    action, number, result = gh_adapter(run=run).open_or_update("feat", "plan", "", "")
    assert (action, number, result.ok) == ("create", 123, True)
    _assert_pr_call(
        run.calls[1],
        [
            "gh",
            "pr",
            "create",
            "--base",
            "plan",
            "--head",
            "feat",
            "--title",
            "feat",
            "--body",
            "Automated PR for branch feat",
        ],
    )


def test_open_or_update_reports_an_unrunnable_lookup_as_error_without_creating():
    run = RecordingRun(subprocess.TimeoutExpired(["gh"], 60))
    action, number, result = gh_adapter(run=run).open_or_update("feat", "main", "t", "b")
    assert (action, number, result.returncode) == ("error", None, 127)
    assert len(run.calls) == 1


@pytest.mark.parametrize("stdout", ["{bad json", "[]", '"str"', "42"])
def test_open_or_update_reports_invalid_view_json_as_error_without_creating(stdout):
    run = RecordingRun((0, stdout, ""))
    action, number, result = gh_adapter(run=run).open_or_update("feat", "main", "t", "b")
    assert (action, number, result.ok) == ("error", None, False)
    assert bool(result.error) is True
    assert len(run.calls) == 1


def test_missing_gh_is_unavailable_and_never_spawns():
    run = RecordingRun()
    github = gh_adapter(run=run, which=lambda _: None)
    assert github.available is False
    for result in (
        github.gh_result(["pr", "checks", "1", "--json", CI_CHECK_FIELDS], 5),
        github.gh_result(["pr", "view", "b", "--json", MERGEABILITY_FIELDS]),
        github.gh_result(["pr", "review", "1", "--comment", "--body", "r"]),
        github.gh_result(["pr", "comment", "1", "--body", "r"]),
        github.open_or_update("b", "main", "t", "b")[2],
    ):
        assert (result.available, result.ok, result.returncode) == (False, False, 127)
    assert run.calls == []


@pytest.mark.parametrize("exc", [OSError(f"exec failed {TOKEN}"), subprocess.TimeoutExpired(["gh", TOKEN], 60)])
def test_spawn_failures_become_redacted_127_results(exc):
    result = gh_adapter(run=RecordingRun(exc)).gh_result(["pr", "review", "1", "--comment", "--body", "r"])
    assert (result.returncode, result.ok) == (127, False)
    assert result.error and TOKEN not in result.error and TOKEN not in result.stderr


def test_stderr_and_output_are_redacted_while_json_stdout_is_byte_identical():
    payload = json.dumps([{"name": "ci", "link": f"https://x/{TOKEN}"}])
    github = gh_adapter(run=RecordingRun((1, payload, f"bad token {TOKEN}")))
    result = github.gh_result(["pr", "checks", "1", "--json", CI_CHECK_FIELDS], 5)
    assert result.stdout == payload
    assert TOKEN not in result.stderr
    assert TOKEN not in result.output


def test_merge_runner_forwards_proxy_env_the_merge_timeout_and_defaults_cwd(monkeypatch):
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    run = RecordingRun((0, "out", "err"), (0, "out2", ""), (0, "out3", ""))
    proc = gh_adapter(run=run, which=lambda _: None).gh(["repo", "view"])
    argv, kwargs = run.calls[0]
    assert argv == ["gh", "repo", "view"]
    assert (kwargs["cwd"], kwargs["timeout"]) == ("/repo", 120)
    assert kwargs["env"]["HTTP_PROXY"] == PROXY["HTTP_PROXY"] and kwargs["env"]["DOCKER_CLI_HINTS"] == "false"
    assert (proc.args, proc.returncode, proc.stdout, proc.stderr) == (["gh", "repo", "view"], 0, "out", "err")
    gh_adapter(run=run, proxy_env=None).gh(["repo", "view"])
    assert "HTTP_PROXY" not in run.calls[1][1]["env"] and run.calls[1][1]["env"]["DOCKER_CLI_HINTS"] == "false"
    gh_adapter(run=run).gh(["pr", "list"], "/elsewhere")
    assert run.calls[2][1]["cwd"] == "/elsewhere"


def test_merge_runner_turns_a_missing_binary_into_a_127_process():
    proc = gh_adapter(run=RecordingRun(FileNotFoundError(f"no gh {TOKEN}"))).gh(["repo", "view"])
    assert proc.returncode == 127 and TOKEN not in proc.stderr


def test_pr_head_sha_reads_head_ref_oid_or_none():
    run = RecordingRun((0, json.dumps({"headRefOid": "abc"}), ""), (1, "", "boom"), (0, "not json", ""))
    github = gh_adapter(run=run)
    assert github.pr_head_sha("7", 10) == "abc"
    assert run.calls[0][0] == ["gh", "pr", "view", "7", "--json", "headRefOid"]
    assert run.calls[0][1]["timeout"] == 10 and run.calls[0][1]["env"]["HTTP_PROXY"] == PROXY["HTTP_PROXY"]
    assert github.pr_head_sha("7") is None
    assert github.pr_head_sha("7") is None
    assert github.pr_head_sha("") is None and len(run.calls) == 3
    assert gh_adapter(run=RecordingRun(), which=lambda _: None).pr_head_sha("7") is None


def test_rerun_run_of_failed_jobs_pins_argv_cwd_env_and_timeout_and_reads_the_exit_code():
    run = RecordingRun((0, "", ""), (1, "", "run is not failed"))
    github = gh_adapter(run=run)
    assert github.rerun_run("4242", 10, failed_only=True) is True
    _assert_pr_call(run.calls[0], ["gh", "run", "rerun", "4242", "--failed"], 10)
    assert github.rerun_run("4242", failed_only=True) is False
    assert run.calls[1][1]["timeout"] == 60


def test_rerun_run_reruns_the_whole_run_without_failed_and_reads_the_exit_code():
    run = RecordingRun((0, "", ""), (1, "", "cannot rerun"))
    github = gh_adapter(run=run)
    assert github.rerun_run("77") is True
    _assert_pr_call(run.calls[0], ["gh", "run", "rerun", "77"], 30.0)
    assert github.rerun_run("77", 5) is False
    assert run.calls[1][1]["timeout"] == 5


def test_rerun_run_is_false_when_gh_is_missing_or_cannot_be_spawned():
    run = RecordingRun()
    assert gh_adapter(run=run, which=lambda _: None).rerun_run("1") is False
    assert run.calls == []
    assert gh_adapter(run=RecordingRun(OSError("exec failed"))).rerun_run("1") is False
    assert gh_adapter(run=RecordingRun(subprocess.TimeoutExpired(["gh"], 30))).rerun_run("1") is False


def test_gh_run_rerunner_dispatches_through_the_injected_adapter_and_builds_one_from_the_proxy_env():
    from sandbox_executor.flow.github.ci_head_reruns import gh_run_rerunner

    from tests.flow.github.fake_github import FakeGitHub

    fake = FakeGitHub()
    assert gh_run_rerunner("/repo", PROXY, fake)("9") is True
    assert fake.methods() == ["rerun_run"]
    run = RecordingRun((0, "", ""))
    built = GitHubAdapter("/repo", PROXY, run=run)
    assert gh_run_rerunner("/repo", PROXY, built)("9") is True
    _assert_pr_call(run.calls[0], ["gh", "run", "rerun", "9"], 30.0)
    assert gh_run_rerunner("/repo", PROXY, FakeGitHub(rerun_ok=False))("9") is False


def test_rerun_run_of_failed_jobs_is_false_when_gh_is_missing_or_cannot_be_spawned():
    run = RecordingRun()
    assert gh_adapter(run=run, which=lambda _: None).rerun_run("1", 10, failed_only=True) is False
    assert run.calls == []
    assert gh_adapter(run=RecordingRun(OSError("exec failed"))).rerun_run("1", 10, failed_only=True) is False
    assert (
        gh_adapter(run=RecordingRun(subprocess.TimeoutExpired(["gh"], 10))).rerun_run("1", 10, failed_only=True)
        is False
    )


@pytest.mark.parametrize("flag", ["--merge", "--squash"])
def test_merge_argv_builds_the_explicit_message_and_match_head_commit_argv(flag):
    explicit_message = ["--subject", "feat: x (#5)", "--body", "Merges pull request #5."]
    assert merge_argv(5, flag, "abc", MESSAGE) == [
        *("pr", "merge", "5", flag),
        *explicit_message,
        *("--match-head-commit", "abc"),
    ]


@pytest.mark.parametrize(("flag", "sha"), [("--rebase", "abc"), ("--auto", "abc"), ("--admin", "abc"), ("--merge", "")])
def test_merge_argv_refuses_other_flags(flag, sha):
    with pytest.raises(ValueError):
        merge_argv(5, flag, sha, MESSAGE)


@pytest.mark.parametrize("flag", ["--merge", "--squash"])
@pytest.mark.parametrize(
    ("message", "fragment"),
    [
        (MergeMessage("Co-authored-by: Agent (#5)", "Merges pull request #5."), "the subject carries the attribution"),
        (MergeMessage("feat: x (#5)", "Merges.\n\nGenerated-by: Agent"), "the body carries the attribution"),
        (MergeMessage(" ", "Merges pull request #5."), "blank subject"),
        (MergeMessage("feat: x (#5)", ""), "blank body"),
    ],
    ids=["attributed-subject", "attributed-body", "blank-subject", "blank-body"],
)
def test_merge_argv_refuses_an_attributed_or_blank_message(flag, message, fragment):
    with pytest.raises(ValueError, match=fragment):
        merge_argv(5, flag, "abc", message)


@pytest.mark.parametrize(
    "write",
    [
        lambda a: a.gh_result(["pr", "review", "1", "--approve", "--body", "report"]),
        lambda a: a.gh_result(["pr", "comment", "1", "--body", "report"]),
        lambda a: a.gh(merge_argv(1, "--merge", "abc", MESSAGE)),
    ],
)
def test_adapter_writes_still_reach_the_suite_write_guard(write, gh_write_guard: list[str]):
    github = GitHubAdapter("/nonexistent-repo", which=lambda _: "/usr/bin/gh")
    with pytest.raises(GhWriteBlockedError):
        write(github)
    assert len(gh_write_guard) == 1
    gh_write_guard.clear()


def test_open_or_update_create_still_reaches_the_write_guard(gh_write_guard: list[str]):
    real_run = subprocess.run

    def view_misses_then_real(argv: list[str], **kwargs: Any) -> Any:
        if argv[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(argv, 1, "", "no pull requests found")
        return real_run(argv, **kwargs)

    with pytest.raises(GhWriteBlockedError):
        GitHubAdapter("/nonexistent-repo", run=view_misses_then_real, which=lambda _: "/x/gh").open_or_update(
            "feat", "main", "t", "b"
        )
    assert gh_write_guard[0].startswith("gh pr create")
    gh_write_guard.clear()


def test_global_subprocess_and_which_patches_still_intercept(monkeypatch):
    run = RecordingRun((0, "[]", ""))
    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr("shutil.which", lambda _: "/patched/gh")
    github = GitHubAdapter("/repo")
    assert github.available is True
    github.gh_result(["pr", "checks", "1", "--json", CI_CHECK_FIELDS], 5)
    assert run.calls[0][0][:3] == ["gh", "pr", "checks"]


def test_adapter_modules_spawn_only_through_subprocess_run():
    for module in (adapter_module, adapter_runner):
        source = Path(inspect.getfile(module)).read_text(encoding="utf-8")
        assert "Popen(" not in source and "shell=True" not in source and "os.exec" not in source
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.arg | ast.keyword) and node.arg in ("run", "which"):
                default_bound = isinstance(node, ast.keyword) and isinstance(node.value, ast.Attribute)
                assert not default_bound, "run/which must be looked up at call time"


@pytest.mark.parametrize("state", ["MERGED", "CLOSED", "merged", "closed"])
def test_pr_view_number_ignores_inactive_pr_states(state: str) -> None:
    payload = json.dumps({"number": 42, "title": "Done", "state": state})
    result = gh_adapter(run=RecordingRun((0, payload, ""))).pr_view_number("feat")
    assert (result.ok, result.returncode, result.stdout, result.error) == (False, 1, "", "")


def test_pr_view_number_returns_open_pr_payload_intact() -> None:
    payload = json.dumps({"number": 42, "title": "Active", "state": "OPEN"})
    result = gh_adapter(run=RecordingRun((0, payload, ""))).pr_view_number("feat")
    assert (result.ok, result.returncode, result.stdout, result.error) == (True, 0, payload, "")


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_open_or_update_creates_new_pr_when_branch_pr_is_inactive(state: str) -> None:
    inactive_view = json.dumps({"number": 42, "title": "Old", "state": state})
    run = RecordingRun((0, inactive_view, ""), (0, "https://github.com/o/r/pull/456\n", ""))
    action, number, result = gh_adapter(run=run).open_or_update("feat", "main", "Title", "Body")
    assert (action, number, result.ok) == ("create", 456, True)
    assert len(run.calls) == 2
    assert run.calls[1][0][:3] == ["gh", "pr", "create"]


def test_open_or_update_edits_open_pr() -> None:
    open_view = json.dumps({"number": 99, "title": "Old", "state": "OPEN"})
    run = RecordingRun((0, open_view, ""), (0, "ok", ""))
    action, number, result = gh_adapter(run=run).open_or_update("feat", "main", "New title", "New body")
    assert (action, number, result.ok) == ("edit", 99, True)
    _assert_pr_call(run.calls[1], ["gh", "pr", "edit", "feat", "--title", "New title", "--body", "New body"])


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_open_or_update_refuses_to_edit_inactive_pr_returned_directly_by_pr_view_number(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    from sandbox_executor.flow.github.adapter_runner import GhResult

    run = RecordingRun((0, "https://github.com/o/r/pull/789\n", ""))
    github = gh_adapter(run=run)
    raw_inactive = GhResult(True, 0, json.dumps({"number": 42, "title": "Old", "state": state}), "")
    monkeypatch.setattr(github, "pr_view_number", lambda _branch: raw_inactive)

    action, number, result = github.open_or_update("feat", "main", "Title", "Body")
    assert (action, number, result.ok) == ("create", 789, True)
    assert len(run.calls) == 1
    assert run.calls[0][0][:3] == ["gh", "pr", "create"]


GRAPHQL_REFUSAL = "GraphQL: API rate limit already exceeded for user ID 1234."
NOW = 1_800_000_000.0
RESET = int(NOW) + 300


class StoppedClock:
    def __init__(self) -> None:
        self.slept: list[float] = []

    def now(self) -> float:
        return NOW + sum(self.slept)

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


def _exhausted_graphql_headers() -> tuple[int, str, str]:
    headers = f"HTTP/2.0 200 OK\r\nX-Ratelimit-Remaining: 0\r\nX-Ratelimit-Reset: {RESET}\r\n\r\n{{}}"
    return (1, headers, GRAPHQL_REFUSAL)


@pytest.fixture
def stopped_clock(monkeypatch: pytest.MonkeyPatch) -> StoppedClock:
    from sandbox_executor import github_rate_limit_wait

    clock = StoppedClock()
    monkeypatch.setattr(
        github_rate_limit_wait, "default_clock", github_rate_limit_wait.RateLimitClock(clock.now, clock.sleep)
    )
    return clock


def test_a_pr_creation_refused_by_the_rate_limit_succeeds_after_the_reset(stopped_clock, caplog):
    caplog.set_level("WARNING", logger="sandbox_executor.github_rate_limit_wait")
    run = RecordingRun(
        (1, "", "no pull requests found"),
        (1, "", GRAPHQL_REFUSAL),
        _exhausted_graphql_headers(),
        (0, "https://github.com/o/r/pull/321\n", ""),
    )

    action, number, result = gh_adapter(run=run).open_or_update("feat", "main", "Title", "Confidential body")

    assert (action, number, result.ok) == ("create", 321, True)
    refused_create, header_call, retried_create = run.calls[1:]
    assert refused_create[0][:3] == ["gh", "pr", "create"]
    assert retried_create == refused_create
    assert header_call[0][:4] == ["gh", "api", "--include", "graphql"]
    assert stopped_clock.slept == [302.0]
    assert not [word for argv, _ in run.calls for word in argv if "rate_limit" in word]
    assert "remaining=0, reset=2027-01-15T08:05:00Z" in caplog.text
    assert "Confidential body" not in caplog.text


def test_a_rate_limit_reset_beyond_the_wait_bound_fails_the_pr_creation_as_before(stopped_clock):
    from sandbox_executor.github_rate_limit_wait import rate_limit_wait_bound

    run = RecordingRun((1, "", "no pull requests found"), (1, "", GRAPHQL_REFUSAL), _exhausted_graphql_headers())

    with rate_limit_wait_bound(lambda: 60.0):
        action, number, result = gh_adapter(run=run).open_or_update("feat", "main", "Title", "Body")

    assert (action, number, result.ok, result.returncode) == ("create", None, False, 1)
    assert GRAPHQL_REFUSAL in result.output
    assert len(run.calls) == 3
    assert stopped_clock.slept == []
