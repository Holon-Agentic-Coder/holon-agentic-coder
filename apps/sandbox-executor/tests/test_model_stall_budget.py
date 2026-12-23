import inspect
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor import agent_defaults, cli, git_flow, git_flow_worktrees
from sandbox_executor.budget_limits import resolve_default_stall_seconds
from sandbox_executor.budgets import ENV_TURN_STALL, load_budgets
from sandbox_executor.cli.commands import review
from sandbox_executor.launcher import mounts
from sandbox_executor.launcher.role_model_env import ROLE_MODEL_ENV, env_with_role_model

from tests.env_file_capture import DockerEnvFileRecorder
from tests.review_loop_stubs import EXEC_TARGET

FABLE_MODEL = "claude-fable-5-2"
HOST_MODEL = "claude-haiku-4-5"
LOCAL_MODEL = "qwen3:test"
WORKTREE = "/work/flow-x"
RUNNER_ROLES = ("planner", "executor", "review-loop")


@pytest.mark.parametrize(
    ("model", "turn_seconds", "expected"),
    [
        (FABLE_MODEL, 3600.0, 600.0),
        ("Anthropic/Claude-Fable-5-2 ", 3600.0, 600.0),
        (FABLE_MODEL, 450.0, 450.0),
        (FABLE_MODEL, None, 600.0),
        ("claude-opus-5-5", 3600.0, 300.0),
        ("claude-haiku-4-5", 3600.0, 90.0),
        ("   ", 3600.0, 90.0),
    ],
)
def test_model_table_decides_the_default_stall_budget(model: str, turn_seconds: float | None, expected: float) -> None:
    assert resolve_default_stall_seconds({"HOLON_MODEL": model}, turn_seconds) == expected


def test_long_thinking_agent_keeps_300_seconds() -> None:
    env = {"HOLON_AGENT": "codex", "HOLON_MODEL": "plain-model"}
    assert resolve_default_stall_seconds(env, 3600.0) == 300.0


def test_fable_alias_from_the_command_line_gets_600_seconds() -> None:
    resolved_model = agent_defaults.resolve_model("claude-agent", "fable", {}, log=False).value
    assert "claude-fable" in resolved_model
    assert load_budgets({"HOLON_MODEL": resolved_model}).turn.stall_seconds == 600.0


@pytest.mark.parametrize(("raw", "expected"), [("0", 0.0), ("45", 45.0), ("900", 900.0)])
def test_explicit_stall_setting_wins_over_the_model_default(raw: str, expected: float) -> None:
    env = {"HOLON_MODEL": FABLE_MODEL, ENV_TURN_STALL: raw}
    assert load_budgets(env).turn.stall_seconds == expected


def _remove_holon_env(patcher: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("HOLON_"):
            patcher.delenv(name)


def _install_launch_fakes(patcher: pytest.MonkeyPatch) -> DockerEnvFileRecorder:
    recorder = DockerEnvFileRecorder()
    patcher.setattr(subprocess, "run", recorder)
    patcher.setattr(shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    patcher.setattr(git_flow, "sandbox_worktree_mounts", lambda *_args, **_kwargs: [])
    patcher.setattr(mounts, "get_agent_session_mounts", lambda _agent_id: [])
    patcher.setattr(mounts, "resolve_github_token", lambda: (None, "none"))
    return recorder


@pytest.fixture
def launch_recorder(monkeypatch: pytest.MonkeyPatch) -> DockerEnvFileRecorder:
    _remove_holon_env(monkeypatch)
    return _install_launch_fakes(monkeypatch)


def _dispatch_flag_only_launch(role: str, model: str = FABLE_MODEL) -> list[str]:
    positional_args = ["I-1-x/P-1-a/_", "claude-agent", model]
    assert cli.dispatch_role_agent(role, "claude-agent", model, positional_args, target_worktree=WORKTREE) == 0
    return positional_args


def _launch_without_model() -> None:
    assert (
        cli.run_docker_container("planner", "holon/agent-claude", [], agent_id="claude", target_worktree=WORKTREE) == 0
    )


def _run_container_review_command(monkeypatch: pytest.MonkeyPatch, agent: str, model: str) -> None:
    monkeypatch.setattr(sys, "argv", ["holon", "review-loop", EXEC_TARGET, f"--agent={agent}", f"--model={model}"])
    monkeypatch.setattr(cli, "detect_holon_coherence", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(review, "fetch_review_branches", lambda *_args: None)
    monkeypatch.setattr(git_flow_worktrees, "resolve_review_worktree", lambda worktree, *_args: worktree)
    monkeypatch.setattr(review, "default_branch_worktree_allowed", lambda *_args: True)
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 0


def test_role_model_replaces_the_host_model_without_mutating_the_input() -> None:
    host_env = {ROLE_MODEL_ENV: HOST_MODEL, "HOLON_ROLE": "planner"}
    assert env_with_role_model(host_env, f" {FABLE_MODEL} ") == {ROLE_MODEL_ENV: FABLE_MODEL, "HOLON_ROLE": "planner"}
    assert host_env == {ROLE_MODEL_ENV: HOST_MODEL, "HOLON_ROLE": "planner"}


@pytest.mark.parametrize("model", [None, "", "   "])
def test_blank_or_missing_role_model_leaves_the_env_equal(model: str | None) -> None:
    host_env = {ROLE_MODEL_ENV: HOST_MODEL}
    with_role_model = env_with_role_model(host_env, model)
    assert with_role_model == host_env
    assert with_role_model is not host_env
    assert env_with_role_model({}, model) == {}


@pytest.mark.parametrize("role", RUNNER_ROLES)
def test_watch_slots_style_flag_only_launch_resolves_600_seconds_in_the_container_env(
    launch_recorder: DockerEnvFileRecorder, role: str
) -> None:
    assert ROLE_MODEL_ENV not in os.environ
    positional_args = _dispatch_flag_only_launch(role)
    [env_file] = launch_recorder.env_files
    [docker_argv] = launch_recorder.argvs
    assert env_file[ROLE_MODEL_ENV] == FABLE_MODEL
    assert env_file["HOLON_ROLE"] == role
    assert load_budgets(env_file).turn.stall_seconds == 600.0
    assert docker_argv[-len(positional_args) :] == positional_args
    assert all(ROLE_MODEL_ENV not in argument for argument in docker_argv)


def test_flag_model_wins_over_host_model(
    launch_recorder: DockerEnvFileRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ROLE_MODEL_ENV, HOST_MODEL)
    _dispatch_flag_only_launch("executor")
    [env_file] = launch_recorder.env_files
    assert env_file[ROLE_MODEL_ENV] == FABLE_MODEL
    assert load_budgets(env_file).turn.stall_seconds == 600.0


def test_launch_without_model_leaves_the_env_as_before(
    launch_recorder: DockerEnvFileRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    _launch_without_model()
    monkeypatch.setenv(ROLE_MODEL_ENV, f" {HOST_MODEL}")
    _launch_without_model()
    env_file_without_host_model, env_file_with_host_model = launch_recorder.env_files
    assert ROLE_MODEL_ENV not in env_file_without_host_model
    assert env_file_with_host_model == {**env_file_without_host_model, ROLE_MODEL_ENV: f" {HOST_MODEL}"}


def test_host_explicit_stall_setting_wins_in_the_container_env(
    launch_recorder: DockerEnvFileRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_TURN_STALL, "0")
    _dispatch_flag_only_launch("review-loop")
    [env_file] = launch_recorder.env_files
    assert env_file[ROLE_MODEL_ENV] == FABLE_MODEL
    assert load_budgets(env_file).turn.stall_seconds == 0.0


def test_container_review_command_carries_the_flag_model(
    launch_recorder: DockerEnvFileRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_container_review_command(monkeypatch, "claude-agent", FABLE_MODEL)
    [env_file] = launch_recorder.env_files
    [docker_argv] = launch_recorder.argvs
    assert env_file[ROLE_MODEL_ENV] == FABLE_MODEL
    assert env_file["HOLON_ROLE"] == "review-loop"
    assert load_budgets(env_file).turn.stall_seconds == 600.0
    assert docker_argv[docker_argv.index(EXEC_TARGET) :][:3] == [EXEC_TARGET, "claude-agent", FABLE_MODEL]


def test_container_review_command_keeps_the_single_local_provider(
    launch_recorder: DockerEnvFileRecorder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HOLON_LOCAL_LLM", "1")
    monkeypatch.setenv("HOLON_LOCAL_BASE_URL", "http://localhost:8081/v1")
    monkeypatch.setenv("HOLON_LOCAL_MODELS", LOCAL_MODEL)
    monkeypatch.setenv("HOLON_LOCAL_CONTEXT_WINDOW", "32768")
    assert cli.run_docker_container("review-loop", "holon/agent-pi", [], agent_id="pi", target_worktree=WORKTREE) == 0
    _run_container_review_command(monkeypatch, "pi-agent", LOCAL_MODEL)
    env_file_without_model, env_file_with_flag_model = launch_recorder.env_files
    assert ROLE_MODEL_ENV not in env_file_without_model
    assert env_file_with_flag_model[ROLE_MODEL_ENV] == LOCAL_MODEL
    assert env_file_with_flag_model["HOLON_AGENT_PROVIDER"] == env_file_without_model["HOLON_AGENT_PROVIDER"]


def _source_root_under_test() -> str:
    budgets_source_file = inspect.getsourcefile(load_budgets)
    assert budgets_source_file is not None
    return str(Path(budgets_source_file).resolve().parents[1])


def _child_interpreter_stall_seconds(container_env_file: dict[str, str]) -> float:
    host_env = {name: value for name, value in os.environ.items() if not name.startswith("HOLON_")}
    program = (
        "import os; "
        "from sandbox_executor.budgets import load_budgets; "
        "print(load_budgets(os.environ).turn.stall_seconds)"
    )
    completed = subprocess.run(
        [sys.executable, "-c", program],
        env={**host_env, **container_env_file, "PYTHONPATH": _source_root_under_test()},
        check=True,
        capture_output=True,
        text=True,
    )
    return float(completed.stdout.strip())


def test_child_interpreter_under_the_flag_only_launch_env_resolves_600_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as launch_scope:
        _remove_holon_env(launch_scope)
        recorder = _install_launch_fakes(launch_scope)
        _dispatch_flag_only_launch("review-loop")
    [env_file] = recorder.env_files
    assert ENV_TURN_STALL not in env_file
    assert _child_interpreter_stall_seconds(env_file) == 600.0
