from __future__ import annotations

import errno
import functools
import json
import os
import stat
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.agent_runner import get_runner, runners
from sandbox_executor.artefacts import PLAN_SPEC, ArtefactReport
from sandbox_executor.budgets import StageTimer
from sandbox_executor.entrypoint import conflict_resolver, planner_run, review_loop_resolver
from sandbox_executor.entrypoint.conflict_resolver_verify import AGENT_FAILED
from sandbox_executor.entrypoint.executor.failure_cause import execution_failure_cause
from sandbox_executor.entrypoint.executor.outcome import classify_execution_outcome
from sandbox_executor.entrypoint.planner_helpers import _quota_stop_of
from sandbox_executor.entrypoint.resolver_prompt_delivery import ARGV_ENTRY_LIMIT_BYTES, delivered_prompt
from sandbox_executor.entrypoint.review_loop_resolver import ResolverTurnError
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.plan_attempt import read_failure_detail
from sandbox_executor.quota_park import read_quota_stop
from sandbox_executor.review_failure import missing_report_reason
from sandbox_executor.turns import AuthoringOutcome, TurnResult, run_turn

ARGUMENT_LIST_TOO_LONG = os.strerror(errno.E2BIG)
OVERSIZED_PROMPT = "Resolve the conflict in `café.py`.\n" * 5000 + "END OF PROMPT"
STDIN_RUNNERS = {"pi", "claude", "codex", "opencode"}
PROMPT_FILE_PATTERN = "resolver_prompt-*"

DISPOSITIONS = [{"id": "FIND-001", "disposition": "applied", "rejection_reason": None}]
RECORDER_SOURCE = """
import sys
from pathlib import Path

record_dir, failing_turns = Path(sys.argv[1]), int(sys.argv[2])
reported_dispositions, agent_args = sys.argv[3], sys.argv[4:]
file_references = [entry[1:] for entry in agent_args if entry.startswith("@")]
prompt = Path(file_references[0]).read_bytes() if file_references else sys.stdin.buffer.read()
turn = len(list(record_dir.glob("prompt-*"))) + 1
(record_dir / f"prompt-{turn}").write_bytes(prompt)
if turn <= failing_turns:
    sys.exit("getaddrinfo ENOTFOUND host.invalid")
(record_dir / "dispositions.json").write_text(reported_dispositions)
"""

every_runner = pytest.mark.parametrize("runner_name", sorted(runners))


@pytest.fixture
def prompt_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "system-tmp"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    directory = tmp_path / "worktree"
    directory.mkdir()
    return directory


@pytest.fixture
def stubbed_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_SECRET_BUNDLE_PATH", "/nonexistent/holon_auth.json")
    monkeypatch.setenv("HOLON_AGENT_KEY", "dummy")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")


def _route_naming_runner() -> Any:
    return SimpleNamespace(
        uses_stdin=True,
        build_cmd=lambda model, prompt_file, _intent_file, _prompt: ["by-file", model, prompt_file],
        build_command=lambda prompt, model: ["by-argv", model, prompt],
    )


def _refuse_to_start(*_args: Any, **_kwargs: Any) -> None:
    raise OSError(errno.E2BIG, ARGUMENT_LIST_TOO_LONG, "agent")


refused_run_turn = functools.partial(run_turn, popen_factory=_refuse_to_start)


def test_a_refused_start_records_the_operating_system_error() -> None:
    result = refused_run_turn(["agent", "prompt"])

    assert result.returncode == 127
    assert result.stderr.startswith("Failed to start agent: ")
    assert result.start_error == ARGUMENT_LIST_TOO_LONG


def test_a_start_error_without_an_errno_keeps_the_exception_text() -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no process slots")

    assert run_turn(["agent"], popen_factory=refuse).start_error == "no process slots"


def test_a_missing_command_records_a_start_error(tmp_path: Path) -> None:
    result = run_turn([str(tmp_path / "no-such-agent")])

    assert result.returncode == 127
    assert result.start_error == os.strerror(errno.ENOENT)


def test_a_started_process_that_fails_has_no_start_error() -> None:
    result = run_turn([sys.executable, "-c", "raise SystemExit(3)"], poll_interval=0.01)

    assert result.returncode == 3
    assert result.start_error is None


@every_runner
def test_an_oversized_prompt_stays_off_argv(runner_name: str, prompt_dir: Path, stubbed_credentials: None) -> None:
    with delivered_prompt(get_runner(runner_name), "model", OVERSIZED_PROMPT) as delivery:
        assert delivery is not None
        assert max(len(os.fsencode(entry)) + 1 for entry in delivery.cmd) < ARGV_ENTRY_LIMIT_BYTES


@every_runner
def test_the_prompt_file_is_private_and_lives_as_long_as_the_context(
    runner_name: str, prompt_dir: Path, worktree: Path, stubbed_credentials: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(worktree)
    with delivered_prompt(get_runner(runner_name), "model", OVERSIZED_PROMPT):
        (prompt_file,) = prompt_dir.glob(PROMPT_FILE_PATTERN)
        assert prompt_file.read_text(encoding="utf-8") == OVERSIZED_PROMPT
        assert stat.S_IMODE(prompt_file.stat().st_mode) == 0o600
        assert list(worktree.iterdir()) == []

    assert list(prompt_dir.glob(PROMPT_FILE_PATTERN)) == []


@every_runner
def test_the_prompt_file_is_removed_when_the_turn_raises(
    runner_name: str, prompt_dir: Path, stubbed_credentials: None
) -> None:
    with (
        pytest.raises(RuntimeError, match="turn crashed"),
        delivered_prompt(get_runner(runner_name), "model", OVERSIZED_PROMPT),
    ):
        assert len(list(prompt_dir.glob(PROMPT_FILE_PATTERN))) == 1
        raise RuntimeError("turn crashed")

    assert list(prompt_dir.glob(PROMPT_FILE_PATTERN)) == []


@every_runner
def test_the_prompt_file_reaches_the_agent_by_its_own_route(
    runner_name: str, prompt_dir: Path, stubbed_credentials: None
) -> None:
    with delivered_prompt(get_runner(runner_name), "model", OVERSIZED_PROMPT) as delivery:
        assert delivery is not None
        (prompt_file,) = prompt_dir.glob(PROMPT_FILE_PATTERN)
        file_references = [entry for entry in delivery.cmd if entry.startswith("@")]
        if runner_name in STDIN_RUNNERS:
            assert delivery.run_turn_kwargs == {"stdin_file": str(prompt_file)}
            assert file_references == []
        else:
            assert delivery.run_turn_kwargs == {}
            assert file_references == [f"@{prompt_file}"]


@pytest.mark.parametrize(
    ("prompt", "route"),
    [
        ("x" * (ARGV_ENTRY_LIMIT_BYTES - 1), "by-argv"),
        ("x" * ARGV_ENTRY_LIMIT_BYTES, "by-file"),
        ("é" * (ARGV_ENTRY_LIMIT_BYTES // 2), "by-file"),
    ],
    ids=["one-byte-under", "at-the-limit", "multi-byte"],
)
def test_the_route_depends_on_the_encoded_size(prompt: str, route: str, prompt_dir: Path) -> None:
    with delivered_prompt(_route_naming_runner(), "model", prompt) as delivery:
        assert delivery is not None
        assert delivery.cmd[0] == route


@every_runner
def test_a_small_prompt_keeps_the_command_of_the_runner(runner_name: str, prompt_dir: Path) -> None:
    runner = get_runner(runner_name)
    with delivered_prompt(runner, "model", "small prompt") as delivery:
        assert delivery is not None
        assert delivery.cmd == runner.build_command("small prompt", "model")
        assert delivery.run_turn_kwargs == {}
        assert list(prompt_dir.glob(PROMPT_FILE_PATTERN)) == []


@pytest.mark.parametrize("prompt", ["small prompt", OVERSIZED_PROMPT], ids=["small", "oversized"])
def test_a_runner_with_only_compose_cmd_keeps_its_command(prompt: str, prompt_dir: Path) -> None:
    runner: Any = SimpleNamespace(compose_cmd=lambda model, text: ["composed", model, text])
    with delivered_prompt(runner, "model", prompt) as delivery:
        assert delivery is not None
        assert delivery.cmd == ["composed", "model", prompt]
        assert delivery.run_turn_kwargs == {}
        assert list(prompt_dir.glob(PROMPT_FILE_PATTERN)) == []


@pytest.mark.parametrize("prompt", ["small prompt", OVERSIZED_PROMPT], ids=["small", "oversized"])
def test_a_runner_that_builds_no_command_yields_nothing(prompt: str) -> None:
    runner: Any = SimpleNamespace()
    with delivered_prompt(runner, "model", prompt) as delivery:
        assert delivery is None


def test_missing_credentials_refuse_an_oversized_prompt_and_leave_no_file(
    prompt_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOLON_SECRET_BUNDLE_PATH", "/nonexistent/holon_auth.json")
    with pytest.raises(CliRefusal), delivered_prompt(get_runner("codex"), "model", OVERSIZED_PROMPT):
        pytest.fail("the turn must not start without credentials")

    assert list(prompt_dir.glob(PROMPT_FILE_PATTERN)) == []


class _AgentRecorder:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.failing_turns = 0
        self.script = directory / "recorder.py"
        self.script.write_text(RECORDER_SOURCE, encoding="utf-8")

    def run_turn(self, cmd: list[str], **kwargs: Any) -> TurnResult:
        recorder_args = [str(self.directory), str(self.failing_turns), json.dumps(DISPOSITIONS)]
        recorder_cmd = [sys.executable, str(self.script), *recorder_args, *cmd[1:]]
        return run_turn(recorder_cmd, poll_interval=0.01, **kwargs)

    def received_prompts(self) -> list[str]:
        return [path.read_text(encoding="utf-8") for path in sorted(self.directory.glob("prompt-*"))]


@pytest.fixture
def recorder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stubbed_credentials: None) -> _AgentRecorder:
    directory = tmp_path / "recorder"
    directory.mkdir()
    agent_recorder = _AgentRecorder(directory)
    monkeypatch.setattr(conflict_resolver, "run_turn", agent_recorder.run_turn)
    monkeypatch.setattr(review_loop_resolver, "run_turn", agent_recorder.run_turn)
    return agent_recorder


@every_runner
def test_the_conflict_resolver_agent_reads_an_oversized_prompt(
    runner_name: str, recorder: _AgentRecorder, prompt_dir: Path, worktree: Path
) -> None:
    assert conflict_resolver.run_agent_turn(str(worktree), runner_name, "model", OVERSIZED_PROMPT) is None
    assert recorder.received_prompts() == [OVERSIZED_PROMPT]
    assert list(prompt_dir.glob(PROMPT_FILE_PATTERN)) == []


@every_runner
def test_the_stage_four_resolver_agent_reads_an_oversized_prompt(
    runner_name: str, recorder: _AgentRecorder, prompt_dir: Path, worktree: Path
) -> None:
    dispositions = review_loop_resolver._run_resolver_agent(
        str(worktree), runner_name, "model", OVERSIZED_PROMPT, str(recorder.directory / "dispositions.json")
    )

    assert dispositions == DISPOSITIONS
    assert recorder.received_prompts() == [OVERSIZED_PROMPT]
    assert list(prompt_dir.glob(PROMPT_FILE_PATTERN)) == []


@every_runner
def test_a_network_retry_reads_the_full_prompt_again(
    runner_name: str, recorder: _AgentRecorder, prompt_dir: Path, worktree: Path
) -> None:
    recorder.failing_turns = 1

    dispositions = review_loop_resolver._run_resolver_agent(
        str(worktree), runner_name, "model", OVERSIZED_PROMPT, str(recorder.directory / "dispositions.json")
    )

    assert dispositions == DISPOSITIONS
    assert recorder.received_prompts() == [OVERSIZED_PROMPT, OVERSIZED_PROMPT]
    assert list(prompt_dir.glob(PROMPT_FILE_PATTERN)) == []


def _conflict_resolver_failure(monkeypatch: pytest.MonkeyPatch, worktree: Path, turn: Callable[..., Any]) -> str:
    monkeypatch.setattr(conflict_resolver, "run_turn", turn)
    verdict = conflict_resolver.run_agent_turn(str(worktree), "claude", "model", "small prompt")
    assert verdict is not None
    assert verdict.verdict == AGENT_FAILED
    return verdict.reason


def _stage_four_resolver_failure(
    monkeypatch: pytest.MonkeyPatch, worktree: Path, turn: Callable[..., Any]
) -> ResolverTurnError:
    monkeypatch.setattr(review_loop_resolver, "run_turn", turn)
    monkeypatch.setattr(review_loop_resolver, "_clock", lambda: 0.0)
    with pytest.raises(ResolverTurnError) as caught:
        review_loop_resolver._run_resolver_agent(
            str(worktree), "claude", "model", "small prompt", str(worktree / "result" / "dispositions.json")
        )
    return caught.value


def test_the_conflict_resolver_names_why_the_agent_could_not_start(
    monkeypatch: pytest.MonkeyPatch, worktree: Path
) -> None:
    reason = _conflict_resolver_failure(monkeypatch, worktree, refused_run_turn)

    assert reason == f"agent turn exited with code 127 ({ARGUMENT_LIST_TOO_LONG})"


def test_the_stage_four_resolver_names_why_the_agent_could_not_start(
    monkeypatch: pytest.MonkeyPatch, worktree: Path
) -> None:
    error = _stage_four_resolver_failure(monkeypatch, worktree, refused_run_turn)

    assert str(error) == f"Resolver agent exited with code 127 ({ARGUMENT_LIST_TOO_LONG}) after 0s"
    assert error.quota_stop is None
    assert error.quota_cause is None


def test_a_result_without_the_start_error_field_keeps_the_plain_exit_code(
    monkeypatch: pytest.MonkeyPatch, worktree: Path
) -> None:
    older_result = SimpleNamespace(returncode=127, stdout="", stderr="command not found")
    conflict_reason = _conflict_resolver_failure(monkeypatch, worktree, lambda *_a, **_kw: older_result)
    stage_four_error = _stage_four_resolver_failure(monkeypatch, worktree, lambda *_a, **_kw: older_result)

    assert conflict_reason == "agent turn exited with code 127"
    assert str(stage_four_error) == "Resolver agent exited with code 127 after 0s"


def test_the_execution_summary_names_why_the_agent_could_not_start() -> None:
    status, summary, breach, _reason = classify_execution_outcome(
        AuthoringOutcome(turns=[refused_run_turn(["agent", "prompt"])])
    )

    assert execution_failure_cause(refused_run_turn(["agent", "prompt"]), datetime.now(UTC)) == ARGUMENT_LIST_TOO_LONG
    assert (status, breach) == ("failure", None)
    assert summary == f"Plan execution failed with exit code 127 ({ARGUMENT_LIST_TOO_LONG})"


def test_the_plan_failure_detail_names_why_the_agent_could_not_start(tmp_path: Path) -> None:
    ctx: Any = SimpleNamespace(repo_dir=str(tmp_path), plan_md_rel="plans/P-1.md")
    outcome = AuthoringOutcome(turns=[refused_run_turn(["agent", "prompt"])])
    with pytest.raises(SystemExit) as exit_info:
        planner_run._fail_on_outcome_errors(
            ctx, outcome, "", StageTimer("plan", 90), run_cmd_fn=lambda *_a, **_kw: pytest.fail("no command is due")
        )

    detail = read_failure_detail(str(tmp_path))
    assert exit_info.value.code == 1
    assert detail == f"the planner agent exited with code 127 ({ARGUMENT_LIST_TOO_LONG})"
    assert read_quota_stop(detail) is None


def test_a_usable_plan_is_kept_when_the_last_turn_could_not_start() -> None:
    usable_report = ArtefactReport("plans/P-1.md", PLAN_SPEC, exists=True, size=PLAN_SPEC.size_floor)

    assert _quota_stop_of(AuthoringOutcome(turns=[refused_run_turn(["agent", "prompt"])], report=usable_report)) is None


def test_the_reviewer_reason_names_why_the_agent_could_not_start() -> None:
    assert ARGUMENT_LIST_TOO_LONG in missing_report_reason(refused_run_turn(["agent", "prompt"]))


@pytest.mark.parametrize(
    ("stderr", "cause"),
    [("command not found", None), ("API Error: 429 rate limit reached", "quota")],
    ids=["plain", "quota"],
)
def test_reports_of_a_result_without_the_start_error_field_are_unchanged(stderr: str, cause: str | None) -> None:
    older_result: Any = SimpleNamespace(returncode=127, stdout="", stderr=stderr, breach=None)

    planner_failure = f"the planner agent exited with code 127 ({cause})" if cause else None
    assert execution_failure_cause(older_result, datetime.now(UTC)) == cause
    assert _quota_stop_of(AuthoringOutcome(turns=[older_result])) == planner_failure
