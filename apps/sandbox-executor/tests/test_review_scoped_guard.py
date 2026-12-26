from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import review_scoped_guard
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.review_ensemble import ReviewerResult, ReviewerStatus, run_reviewer
from sandbox_executor.review_ensemble_serialization import deserialize_reviewer_result, serialize_reviewer_result
from sandbox_executor.review_full_suite_command import FULL_SUITE
from sandbox_executor.review_scoped_guard import (
    BEYOND_LIMIT,
    DEFAULT_TARGETED_COMMAND,
    GUARD_NOT_ACTIVE,
    GUARD_PLUGIN,
    GUARD_VARIABLE,
    PLAIN_FULL_SUITE_SEEN,
    REFUSED_WIDE_RUN,
    REMOVED_GUARD,
    SCOPED_TEST_FILE_LIMIT,
    TARGETED_MODE,
    GuardJudgement,
    default_targeted_turn_env,
    guard_record_path,
    judge_scoped_turn,
    read_guard_record,
    scoped_turn_env,
    targeted_turn_env,
)
from sandbox_executor.review_turn_trace import full_suite_refusal
from sandbox_executor.turns import TurnResult

from tests.test_review_ensemble import FakeRunner, FakeRunnerFactory, make_request, report, seams
from tests.test_review_scoped_hand_back import SCOPED_INPUTS

PLUGIN_SOURCE = Path(__file__).resolve().parents[1] / "entrypoint" / "pytest_guard"
TARGETED = "uv run pytest tests/test_app.py"
STARTED = {"event": "start", "argv": ["pytest"]}
NARROW_RUN = {"event": "allowed", "files": ["tests/test_app.py"]}
WIDE_RUN = {"event": "allowed", "files": [f"tests/test_{number}.py" for number in range(SCOPED_TEST_FILE_LIMIT + 1)]}
REFUSED_START = {"event": "refused", "files": ["tests/test_a.py"], "count": 25}


def test_the_limit_is_twenty_distinct_test_files() -> None:
    assert SCOPED_TEST_FILE_LIMIT == 20


def test_no_environment_is_built_when_the_plugin_file_is_missing(tmp_path: Path) -> None:
    assert scoped_turn_env(str(tmp_path), str(tmp_path / "record.jsonl"), base={}, plugin_dir=str(tmp_path)) is None


def test_the_scoped_environment_keeps_earlier_values_and_never_changes_the_base() -> None:
    base = {"PYTHONPATH": "/home/holon/src", "PYTEST_PLUGINS": "xdist.plugin", "HOME": "/home/holon"}
    snapshot, engine = dict(base), dict(os.environ)
    env = scoped_turn_env("/repo", "/tmp/r.jsonl", base=base, plugin_dir=str(PLUGIN_SOURCE))
    assert env is not None and base == snapshot and dict(os.environ) == engine
    assert env["PYTHONPATH"] == os.pathsep.join((str(PLUGIN_SOURCE), "/home/holon/src"))
    assert env["PYTEST_PLUGINS"] == f"xdist.plugin,{GUARD_PLUGIN}"
    settings = {"limit": SCOPED_TEST_FILE_LIMIT, "record": "/tmp/r.jsonl", "tree": "/repo"}
    assert json.loads(env[GUARD_VARIABLE]) == settings
    assert env["HOME"] == "/home/holon" and GUARD_VARIABLE not in os.environ


def test_the_plugin_is_named_once_even_when_it_is_already_listed() -> None:
    env = scoped_turn_env("/repo", "/r", base={"PYTEST_PLUGINS": GUARD_PLUGIN}, plugin_dir=str(PLUGIN_SOURCE))
    assert env is not None and env["PYTEST_PLUGINS"] == GUARD_PLUGIN


def test_git_runs_unaffected_under_the_scoped_environment() -> None:
    env = scoped_turn_env("/repo", "/r", base=os.environ, plugin_dir=str(PLUGIN_SOURCE))
    result = subprocess.run(["git", "--version"], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0 and result.stdout.startswith("git version")


def test_a_target_without_pytest_runs_its_commands_unaffected(tmp_path: Path) -> None:
    env = scoped_turn_env(str(tmp_path), str(tmp_path / "r.jsonl"), base=os.environ, plugin_dir=str(PLUGIN_SOURCE))
    result = subprocess.run(["sh", "-c", "echo ok"], env=env, capture_output=True, text=True, check=False)
    assert (result.returncode, result.stdout) == (0, "ok\n")
    assert judge_scoped_turn(["sh -c 'echo ok'"], ()) == GuardJudgement()


def test_the_guard_record_lives_outside_the_scratch_directory_and_skips_broken_lines(tmp_path: Path) -> None:
    record = Path(guard_record_path(str(tmp_path / "scratch")))
    assert not record.is_relative_to(tmp_path)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(f"{json.dumps(STARTED)}\nnot json\n[1]\n{json.dumps(NARROW_RUN)}\n", encoding="utf-8")
    assert read_guard_record(str(record)) == (STARTED, NARROW_RUN)
    assert read_guard_record(str(tmp_path / "missing.jsonl")) == ()


@pytest.mark.parametrize(
    "command",
    [
        "env -i pytest tests/test_a.py",
        "env -i PATH=/usr/bin uv run pytest -k a",
        "env -u PYTEST_PLUGINS pytest tests/test_a.py",
        "env --unset=PYTEST_PLUGINS uv run task test",
        "unset PYTEST_PLUGINS",
        f"unset {GUARD_VARIABLE}; pytest tests/test_a.py",
        "export PYTEST_PLUGINS=",
        "PYTEST_PLUGINS= uv run pytest tests/test_a.py",
        f"{GUARD_VARIABLE}='{{}}' pytest",
        f"uv run pytest -p no:{GUARD_PLUGIN} tests/test_a.py",
        f"pytest -pno:{GUARD_PLUGIN} -k a",
        f"PYTEST_ADDOPTS='-p no:{GUARD_PLUGIN}' pytest -k a",
        "bash -c 'env -u PYTEST_PLUGINS pytest'",
    ],
)
def test_a_command_that_removes_the_guard_refuses_the_turn_even_with_a_record(command: str) -> None:
    assert judge_scoped_turn([TARGETED, command], (STARTED, NARROW_RUN)) == GuardJudgement(REMOVED_GUARD, command)


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn PYTEST_PLUGINS src",
        "echo 'unset PYTEST_PLUGINS'",
        f"rg -n 'no:{GUARD_PLUGIN}' docs",
        "env -i grep -rn pytest src",
        "env -u X git status",
        f"cat > notes.md <<'EOF'\nunset {GUARD_VARIABLE}\nEOF",
    ],
)
def test_a_command_that_only_mentions_the_guard_does_not_remove_it(command: str) -> None:
    assert judge_scoped_turn([TARGETED, command], (STARTED, NARROW_RUN)) == GuardJudgement()


def test_a_record_that_shows_tests_ran_beyond_the_limit_refuses_the_turn() -> None:
    judgement = judge_scoped_turn([TARGETED], (STARTED, WIDE_RUN))
    assert judgement.reason == BEYOND_LIMIT and judgement.subject == f"{SCOPED_TEST_FILE_LIMIT + 1} distinct test files"


def test_allowed_runs_are_counted_together_over_the_turn() -> None:
    first, second = (
        {"event": "allowed", "files": [f"tests/test_{number}.py" for number in numbers]}
        for numbers in (range(12), range(6, 18))
    )
    assert judge_scoped_turn([TARGETED], (first, second)) == GuardJudgement()
    third = {"event": "allowed", "files": ["tests/test_x.py", "tests/test_y.py", "tests/test_z.py"]}
    assert judge_scoped_turn([TARGETED], (first, second, third)).reason == BEYOND_LIMIT


def test_a_refused_start_is_flagged_and_the_review_is_kept() -> None:
    judgement = judge_scoped_turn(["uv run pytest -n 2"], (STARTED, REFUSED_START, NARROW_RUN))
    assert judgement == GuardJudgement(flags=(REFUSED_WIDE_RUN, PLAIN_FULL_SUITE_SEEN))


def test_a_plain_full_suite_command_with_a_record_is_only_flagged() -> None:
    assert judge_scoped_turn(["uv run task test"], (STARTED,)) == GuardJudgement(flags=(PLAIN_FULL_SUITE_SEEN,))


def test_a_targeted_run_without_a_record_is_flagged_as_guard_not_active() -> None:
    assert judge_scoped_turn([TARGETED], ()) == GuardJudgement(flags=(GUARD_NOT_ACTIVE,))


def test_a_plain_full_suite_run_without_a_record_is_refused_by_the_text_check() -> None:
    judgement = judge_scoped_turn(["git status", "uv run pytest", "uv run task test"], ())
    assert judgement == GuardJudgement(FULL_SUITE, "uv run pytest (and 1 more)", (GUARD_NOT_ACTIVE,))


def test_a_turn_without_test_commands_and_without_a_record_is_neither_flagged_nor_refused() -> None:
    assert judge_scoped_turn(["git log", "grep -rn pytest src"], ()) == GuardJudgement()


def _shell(command: str) -> dict[str, Any]:
    return {"kind": "shell", "command": command, "duration_seconds": 1.0, "files": []}


def test_the_turn_refusal_names_each_guard_reason() -> None:
    turns = [TurnResult(0, tool_calls=(_shell(TARGETED),))]
    assert full_suite_refusal(turns, (WIDE_RUN,)) == (
        f"scoped review {BEYOND_LIMIT}: {SCOPED_TEST_FILE_LIMIT + 1} distinct test files"
    )
    removal = [TurnResult(0, tool_calls=(_shell("env -u PYTEST_PLUGINS pytest"),))]
    assert full_suite_refusal(removal, (STARTED,)) == f"scoped review {REMOVED_GUARD}: env -u PYTEST_PLUGINS pytest"
    assert full_suite_refusal([TurnResult(0, tool_calls=(_shell("uv run pytest"),))], (STARTED,)) is None


class RecordingTurns:
    def __init__(self, *commands: str, records: tuple[dict[str, Any], ...] = ()) -> None:
        self.commands = commands
        self.records = records
        self.envs: list[Any] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> TurnResult:
        self.envs.append(kwargs["env"])
        watch_path = Path(kwargs["watch_path"])
        watch_path.write_text(report("All good."), encoding="utf-8")
        if self.records:
            lines = "".join(f"{json.dumps(entry)}\n" for entry in self.records)
            Path(guard_record_path(str(watch_path.parent))).write_text(lines, encoding="utf-8")
        return TurnResult(0, tool_calls=tuple(_shell(command) for command in self.commands))


@pytest.fixture
def installed_plugin(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(review_scoped_guard, "GUARD_PLUGIN_DIR", str(PLUGIN_SOURCE))
    return str(PLUGIN_SOURCE)


@pytest.fixture
def absent_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    absent = str(tmp_path / "absent-guard-plugin")
    monkeypatch.setattr(review_scoped_guard, "GUARD_PLUGIN_DIR", absent)
    return absent


def _run(repo: Path, turns: RecordingTurns, *, scoped: bool = True) -> ReviewerResult:
    request = replace(make_request(repo), scoped_inputs=SCOPED_INPUTS if scoped else None)
    return run_reviewer(request, 1, "claude-agent", "model-x", **seams(turns))  # type: ignore[arg-type]


def test_a_scoped_reviewer_turn_runs_under_the_guard_environment(tmp_path: Path, installed_plugin: str) -> None:
    engine = dict(os.environ)
    turns = RecordingTurns(TARGETED, records=(STARTED, NARROW_RUN))
    result = _run(tmp_path, turns)
    (env,) = turns.envs
    settings = json.loads(env[GUARD_VARIABLE])
    assert settings["tree"] == str(tmp_path) and settings["limit"] == SCOPED_TEST_FILE_LIMIT
    assert not Path(settings["record"]).is_relative_to(tmp_path)
    assert env["PYTHONPATH"].split(os.pathsep)[0] == installed_plugin
    assert dict(os.environ) == engine and GUARD_VARIABLE not in os.environ
    assert result.status is ReviewerStatus.COMPLETED and result.guard_flags == ()


class CredentialResolvingRunner(FakeRunner):
    def resolve_credentials(self) -> None:
        os.environ["HOLON_AGENT_KEY"] = "resolved-key"

    def build_cmd(self, model_name: str, prompt_file: str, intent_file: str, full_prompt: str) -> list[str]:
        self.resolve_credentials()
        return super().build_cmd(model_name, prompt_file, intent_file, full_prompt)


class CredentialResolvingFactory(FakeRunnerFactory):
    def __call__(self, agent: str) -> FakeRunner:
        runner = CredentialResolvingRunner()
        self.runners.append(runner)
        return runner


def test_a_scoped_turn_carries_credentials_the_runner_resolves(
    tmp_path: Path, installed_plugin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HOLON_AGENT_KEY", raising=False)
    turns = RecordingTurns(TARGETED, records=(STARTED, NARROW_RUN))
    request = replace(make_request(tmp_path), scoped_inputs=SCOPED_INPUTS)
    run_reviewer(request, 1, "claude-agent", "model-x", **seams(turns, CredentialResolvingFactory()))  # type: ignore[arg-type]
    (env,) = turns.envs
    assert env["HOLON_AGENT_KEY"] == "resolved-key" and GUARD_VARIABLE in env


def test_a_full_review_turn_runs_without_the_guard(tmp_path: Path, installed_plugin: str) -> None:
    turns = RecordingTurns("uv run task test")
    assert _run(tmp_path, turns, scoped=False).status is ReviewerStatus.COMPLETED
    assert turns.envs == [None]


def test_a_scoped_turn_without_the_installed_plugin_runs_without_the_guard(tmp_path: Path, absent_plugin: str) -> None:
    turns = RecordingTurns(TARGETED)
    _run(tmp_path, turns)
    assert turns.envs == [None]


@pytest.mark.parametrize(("plugin_fixture", "guarded"), [("installed_plugin", True), ("absent_plugin", False)])
def test_the_scoped_turn_is_guarded_exactly_when_the_set_plugin_directory_holds_the_plugin(
    tmp_path: Path, request: pytest.FixtureRequest, plugin_fixture: str, guarded: bool
) -> None:
    directory = request.getfixturevalue(plugin_fixture)
    assert (Path(directory) / f"{GUARD_PLUGIN}.py").exists() == guarded
    turns = RecordingTurns(TARGETED)
    _run(tmp_path, turns)
    (env,) = turns.envs
    assert (env is not None) == guarded
    if guarded:
        assert env["PYTHONPATH"].split(os.pathsep)[0] == directory


def test_a_targeted_turn_without_a_record_is_flagged_and_logged(
    tmp_path: Path, absent_plugin: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    result = _run(tmp_path, RecordingTurns(TARGETED))
    assert result.status is ReviewerStatus.COMPLETED
    assert result.guard_flags == (f"{GUARD_NOT_ACTIVE} for claude-agent",)
    assert "guard not active for claude-agent" in caplog.messages


def test_a_full_suite_turn_without_a_record_is_refused_flagged_and_logged(
    tmp_path: Path, absent_plugin: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    result = _run(tmp_path, RecordingTurns("uv run pytest"))
    assert result.status is ReviewerStatus.FAILED
    assert result.reason == f"scoped review {FULL_SUITE}: uv run pytest"
    assert result.guard_flags == (f"{GUARD_NOT_ACTIVE} for claude-agent",)
    assert "guard not active for claude-agent" in caplog.messages


def test_a_refused_wide_start_in_the_record_is_flagged_on_a_kept_review(tmp_path: Path, installed_plugin: str) -> None:
    result = _run(tmp_path, RecordingTurns("uv run pytest -n 2", TARGETED, records=(STARTED, REFUSED_START)))
    assert result.status is ReviewerStatus.COMPLETED
    assert result.guard_flags == (REFUSED_WIDE_RUN, PLAIN_FULL_SUITE_SEEN)


def test_a_wide_run_in_the_record_refuses_the_reviewer(tmp_path: Path, installed_plugin: str) -> None:
    result = _run(tmp_path, RecordingTurns(TARGETED, records=(STARTED, WIDE_RUN)))
    assert result.status is ReviewerStatus.FAILED
    assert result.reason is not None and result.reason.startswith(f"scoped review {BEYOND_LIMIT}")


def test_guard_flags_are_saved_and_a_saved_result_without_them_still_loads() -> None:
    flagged = replace(ReviewerResult.failed(1, "a", "m", "r.md", "boom"), guard_flags=(REFUSED_WIDE_RUN,))
    saved = serialize_reviewer_result(flagged)
    assert saved["guard_flags"] == [REFUSED_WIDE_RUN]
    assert deserialize_reviewer_result(saved).guard_flags == (REFUSED_WIDE_RUN,)
    legacy = {key: value for key, value in saved.items() if key != "guard_flags"}
    assert deserialize_reviewer_result(legacy).guard_flags == ()
    with pytest.raises(ValueError, match="Invalid guard_flags"):
        deserialize_reviewer_result({**saved, "guard_flags": "x"})


def test_the_stage_3_test_run_environment_carries_no_guard(tmp_path: Path) -> None:
    env = frozen_env(cwd=str(tmp_path))
    assert GUARD_VARIABLE not in env
    assert GUARD_PLUGIN not in env.get("PYTEST_PLUGINS", "")
    assert GUARD_PLUGIN not in env.get("PYTHONPATH", "")


def test_the_engine_environment_carries_no_guard() -> None:
    assert GUARD_VARIABLE not in os.environ
    assert GUARD_PLUGIN not in os.environ.get("PYTEST_PLUGINS", "")


def test_targeted_turn_env_sets_targeted_mode_and_command(tmp_path: Path) -> None:
    assert targeted_turn_env(str(tmp_path), base={}, plugin_dir=str(tmp_path)) is None
    env = targeted_turn_env(
        "/repo", base={"HOME": "/h"}, targeted_command="uv run pytest t.py", plugin_dir=str(PLUGIN_SOURCE)
    )
    assert env is not None
    assert json.loads(env[GUARD_VARIABLE]) == {"mode": TARGETED_MODE, "tree": "/repo", "command": "uv run pytest t.py"}
    default_env = targeted_turn_env("/repo", base={}, plugin_dir=str(PLUGIN_SOURCE))
    assert default_env is not None
    assert json.loads(default_env[GUARD_VARIABLE])["command"] == DEFAULT_TARGETED_COMMAND


def test_default_targeted_turn_env_activates_for_execute_or_review_flag_in_argv() -> None:
    assert default_targeted_turn_env("/repo", base={}, argv=["review_loop.py"], plugin_dir=str(PLUGIN_SOURCE)) is None
    assert (
        default_targeted_turn_env(None, base={}, argv=["--targeted-review-tests"], plugin_dir=str(PLUGIN_SOURCE))
        is None
    )
    for flag in ("--targeted-review-tests", "--targeted-execute-tests"):
        env = default_targeted_turn_env("/repo", base={}, argv=["entry.py", flag], plugin_dir=str(PLUGIN_SOURCE))
        assert env is not None
        assert json.loads(env[GUARD_VARIABLE]) == {
            "mode": TARGETED_MODE,
            "tree": "/repo",
            "command": DEFAULT_TARGETED_COMMAND,
        }
