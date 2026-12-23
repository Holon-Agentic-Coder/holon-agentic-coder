from __future__ import annotations

import importlib.metadata
import os
import shutil
import subprocess
import sys
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.agent_runner import SANDBOX_UV_PROJECT_ENVIRONMENT, SANDBOX_WORKSPACE_MOUNT
from sandbox_executor.cli import (
    _run_docker,
    build_network_isolation_args,
    get_agent_session_mounts,
    main,
    run_docker_container,
)
from sandbox_executor.exit_errors import MissingAntigravitySessionError
from sandbox_executor.launcher import container_env, proxy_paths

from tests.cli._helpers import _WORKTREE_MOUNTS, _RecordingDocker
from tests.env_file_capture import DockerEnvFileRecorder
from tests.leak_assertions import make_gh_probe


class _StubCall:
    def __init__(self, return_value: Any = None, side_effect: Any = None) -> None:
        self.return_value = return_value
        self.side_effect = side_effect
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        effect = self.side_effect
        if effect is not None:
            if isinstance(effect, BaseException) or (isinstance(effect, type) and issubclass(effect, BaseException)):
                raise effect
            return effect(*args, **kwargs)
        return self.return_value


def _set_env(monkeypatch: pytest.MonkeyPatch, values: dict[str, str], *, clear: bool = False) -> None:
    if clear:
        for key in list(os.environ):
            monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def _patch_host_publish(monkeypatch: pytest.MonkeyPatch) -> dict[str, _StubCall]:
    stubs: dict[str, _StubCall] = {}
    for name, target, return_value in (
        ("intent_prepare", "intent.prepare_worktree", "/work/flow-x"),
        ("intent_push", "intent.push_checked_out_branch", "I-1-x/_"),
        ("plan_prepare", "plan.prepare_worktree", "/work/flow-x"),
        ("plan_push", "plan.push_checked_out_branch", "I-1-x/P-1/_"),
        ("execute_worktree", "execute.execution_worktree", "/work/flow-x"),
        ("execute_push", "execute.push_checked_out_branch", "I-1-x/P-1/E-2/_"),
    ):
        stub = _StubCall(return_value=return_value)
        monkeypatch.setattr(f"sandbox_executor.cli.commands.{target}", stub)
        stubs[name] = stub
    return stubs


def _patch_docker_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_mounts: list[str],
    run_stub: Any,
) -> None:
    monkeypatch.setattr(
        "sandbox_executor.cli.git_flow.sandbox_worktree_mounts", lambda *_a, **_k: list(_WORKTREE_MOUNTS)
    )
    monkeypatch.setattr("sandbox_executor.launcher.mounts.get_agent_session_mounts", lambda *_a, **_k: session_mounts)
    monkeypatch.setattr(subprocess, "run", run_stub)
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: "/usr/bin/docker")


class TestHolonCLI:
    @pytest.fixture(autouse=True)
    def _stub_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.host = _patch_host_publish(monkeypatch)

    def test_container_receives_the_github_token(self, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh_test_token_123")
        forwarded = container_env.forwarded_env("planner", "antigravity", pin_workspace=False)
        assert forwarded["GITHUB_TOKEN"] == "gh_test_token_123"

    def test_antigravity_macos_missing_session_exits_with_instructions(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(os.path, "exists", lambda _p: False)
        _set_env(monkeypatch, {}, clear=True)
        with pytest.raises(MissingAntigravitySessionError) as exc_info:
            get_agent_session_mounts("antigravity")
        assert exc_info.value.exit_code == 1

    def test_antigravity_macos_missing_session_with_holon_agent_key_allowed(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(os.path, "exists", lambda _p: False)
        _set_env(monkeypatch, {"HOLON_AGENT_KEY": "dummy-token"}, clear=True)
        mounts = get_agent_session_mounts("antigravity")
        assert isinstance(mounts, list)
        assert mounts == []

    def test_codex_session_mounts_tmpfs(self, monkeypatch):
        monkeypatch.setattr(os.path, "exists", lambda _p: True)
        mounts = get_agent_session_mounts("codex")
        assert "-v" in mounts
        assert any("/home/holon/.codex:ro" in m for m in mounts)
        assert "--tmpfs" in mounts
        assert "/home/holon/.codex/log:uid=1000,gid=1000" in mounts
        assert "/home/holon/.codex/cache:uid=1000,gid=1000" in mounts

    def test_all_agent_session_mounts_are_read_only(self, monkeypatch):
        agents = ["antigravity", "antigravity-agent", "claude", "codex", "pi"]
        monkeypatch.setattr(os.path, "exists", lambda _p: True)
        for agent in agents:
            mounts = get_agent_session_mounts(agent)
            for idx, m in enumerate(mounts):
                if m == "-v" and idx + 1 < len(mounts):
                    target = mounts[idx + 1]
                    assert target.endswith(":ro"), f"Mount for agent {agent} is not read-only: {target}"

    def test_build_network_isolation_args_contains_cap_drop(self):
        args = build_network_isolation_args()
        assert "--cap-drop=ALL" in args
        assert "--security-opt=no-new-privileges" in args

    def test_build_network_isolation_args_sinkholes_metadata(self):
        args = build_network_isolation_args()
        assert "--add-host" in args
        assert "169.254.169.254:127.0.0.1" in args
        assert "metadata.google.internal:127.0.0.1" in args
        assert "instance-data:127.0.0.1" in args

    def test_build_network_isolation_args_token_reduce(self):
        args = build_network_isolation_args(token_reduce=True)
        assert "--cap-drop=ALL" in args
        assert "--security-opt=no-new-privileges" in args
        assert "--add-host" in args
        assert "169.254.169.254:127.0.0.1" in args
        assert "--network" not in args

    def test_antigravity_darwin_missing_session_guidance_uses_rw(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(os.path, "exists", lambda _p: False)
        _set_env(monkeypatch, {}, clear=True)
        with pytest.raises(MissingAntigravitySessionError) as refused:
            get_agent_session_mounts("antigravity")
        err_msg = refused.value.message
        assert ":rw" in err_msg
        assert ":ro" not in err_msg

    def test_run_docker_container_includes_network_isolation(self, monkeypatch):
        run_stub = _StubCall(return_value=subprocess.CompletedProcess([], 0))
        _patch_docker_env(monkeypatch, session_mounts=["-v", "/mock:/mock:ro"], run_stub=run_stub)
        _set_env(monkeypatch, {"GITHUB_TOKEN": "secret_token"}, clear=True)
        code = run_docker_container(
            "planner",
            "holon/agent-antigravity",
            ["branch", "agent", "model"],
            agent_id="antigravity",
        )
        assert code == 0
        executed_cmd = run_stub.calls[0][0][0]
        assert "--cap-drop=ALL" in executed_cmd
        assert "--security-opt=no-new-privileges" in executed_cmd
        assert "169.254.169.254:127.0.0.1" in executed_cmd

    def test_run_docker_container(self, monkeypatch):
        docker = DockerEnvFileRecorder()
        run_stub = _StubCall(side_effect=docker)
        _patch_docker_env(monkeypatch, session_mounts=["-v", "/mock:/mock"], run_stub=run_stub)
        _set_env(monkeypatch, {"GITHUB_TOKEN": "secret_token"}, clear=True)
        code = run_docker_container(
            "planner",
            "holon/agent-antigravity",
            ["branch", "agent", "model"],
            agent_id="antigravity",
        )
        assert code == 0
        assert len(run_stub.calls) == 1
        args = run_stub.calls[0][0][0]
        assert "docker" in args
        # why: the token travels in the 0600 env-file, never on the docker command line
        assert not any("secret_token" in arg for arg in args)
        (forwarded,) = docker.env_files
        assert forwarded["GITHUB_TOKEN"] == "secret_token"
        # why: no repository URL, SSH agent or HOLON_* item reaches the container through its command line
        assert f"/work/flow-x:{SANDBOX_WORKSPACE_MOUNT}" in args
        assert forwarded["HOLON_TARGET_WORKTREE"] == SANDBOX_WORKSPACE_MOUNT
        assert not any(a.startswith("HOLON_") for a in args)
        assert f"UV_PROJECT_ENVIRONMENT={SANDBOX_UV_PROJECT_ENVIRONMENT}" in args
        assert not any("HOLON_REPO_URL" in a or "SSH_AUTH_SOCK" in a or "GIT_CONFIG_" in a for a in args)

    def test_run_docker_container_forward_env_vars(self, monkeypatch):
        docker = DockerEnvFileRecorder()
        run_stub = _StubCall(side_effect=docker)
        _patch_docker_env(monkeypatch, session_mounts=["-v", "/mock:/mock"], run_stub=run_stub)
        env = {
            "GITHUB_TOKEN": "my-github-token",
            "HOLON_ROLE": "host-role-should-be-overridden",
            "HOLON_AGENT_KEY": "my-agent-key",
            "HOLON_AGENT_EFFORT": "high",
            "HOLON_AGENT_PROVIDER": "anthropic",
            "SOME_OTHER_VAR": "should-not-be-forwarded",
        }
        _set_env(monkeypatch, env, clear=True)
        code = run_docker_container(
            "planner",
            "holon/agent-antigravity",
            ["branch", "agent", "model"],
            agent_id="antigravity",
        )
        assert code == 0
        assert len(run_stub.calls) == 1
        args = run_stub.calls[0][0][0]
        assert "docker" in args
        (forwarded,) = docker.env_files
        assert forwarded["GITHUB_TOKEN"] == "my-github-token"
        assert forwarded["HOLON_AGENT_KEY"] == "my-agent-key"
        assert not any("my-github-token" in arg or "my-agent-key" in arg for arg in args)
        assert forwarded["HOLON_AGENT_EFFORT"] == "high"
        assert forwarded["HOLON_AGENT_PROVIDER"] == "anthropic"
        assert not any(a.startswith("HOLON_") for a in args)
        programmatic_role_overrides_host = "planner"
        assert forwarded["HOLON_ROLE"] == programmatic_role_overrides_host
        assert not any("SOME_OTHER_VAR" in arg for arg in args)
        assert "SOME_OTHER_VAR" not in forwarded

    def test_run_docker_container_hands_down_the_active_stage_remainder(self, monkeypatch):
        from sandbox_executor.budgets import StageTimer, active_stage_timer

        docker = DockerEnvFileRecorder()
        run_stub = _StubCall(side_effect=docker)
        _patch_docker_env(monkeypatch, session_mounts=["-v", "/mock:/mock"], run_stub=run_stub)
        now = [1000.0]
        timer = StageTimer("execute", 2700, clock=lambda: now[0])
        now[0] += 700
        with monkeypatch.context() as mp:
            _set_env(mp, {"HOLON_STAGE_BUDGET_SECONDS": "9999"}, clear=True)
            with active_stage_timer(timer):
                run_docker_container("planner", "holon/agent-pi", ["branch"], agent_id="pi")
            assert docker.env_files[-1]["HOLON_STAGE_BUDGET_SECONDS"] == "1940"
            assert not any("HOLON_STAGE_BUDGET_SECONDS" in a for a in run_stub.calls[-1][0][0])
        with monkeypatch.context() as mp:
            _set_env(mp, {}, clear=True)
            run_docker_container("planner", "holon/agent-pi", ["branch"], agent_id="pi")
            assert "HOLON_STAGE_BUDGET_SECONDS" not in docker.env_files[-1]
            assert not any("HOLON_STAGE_BUDGET_SECONDS" in a for a in run_stub.calls[-1][0][0])

    def test_run_docker_container_requires_agent_id(self):
        with pytest.raises(TypeError):
            run_docker_container("planner", "holon/agent-antigravity", ["branch"])  # type: ignore[call-arg]

    def test_run_docker_container_intent_creator_requires_intent_file(self, monkeypatch, capsys):
        monkeypatch.setattr(
            "sandbox_executor.cli.git_flow.sandbox_worktree_mounts", lambda *_a, **_k: list(_WORKTREE_MOUNTS)
        )
        monkeypatch.setattr(shutil, "which", lambda *_a, **_k: "/usr/bin/docker")
        rc = run_docker_container("intent-creator", "holon/orchestrator", [], agent_id="antigravity")
        assert rc == 1
        assert "Error: Intent file is mandatory for intent creation." in capsys.readouterr().err

    def test_main_subcommands(self, monkeypatch):
        run_container = _StubCall(return_value=0)
        monkeypatch.setattr("sandbox_executor.launcher.containers.run_docker_container", run_container)

        test_args = [
            "holon",
            "plan",
            "intent_branch_name",
            "--agent",
            "antigravity-agent",
            "--model",
            "gemini-3.5-flash",
        ]
        monkeypatch.setattr(sys, "argv", test_args)
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert run_container.calls == [
            (
                ("planner", "holon/agent-antigravity", ["intent_branch_name", "antigravity-agent", "gemini-3.5-flash"]),
                {
                    "agent_id": "antigravity",
                    "token_reduce": False,
                    "model": "gemini-3.5-flash",
                    "target_worktree": "/work/flow-x",
                },
            )
        ]
        assert self.host["plan_prepare"].calls == [(("intent_branch_name", None, "intent_branch_name"), {})]
        assert self.host["plan_push"].calls == [(("/work/flow-x",), {})]

        run_container.calls.clear()
        monkeypatch.setattr(sys, "argv", ["holon", "intent", "intents/test.json"])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert run_container.calls == [
            (
                ("intent-creator", "holon/orchestrator", []),
                {"agent_id": "antigravity", "intent_file": "intents/test.json", "target_worktree": "/work/flow-x"},
            )
        ]
        assert self.host["intent_push"].calls == [(("/work/flow-x",), {})]

        run_container.calls.clear()
        test_exec_args = [
            "holon",
            "execute",
            "plan_branch_name",
            "--agent",
            "antigravity-agent",
            "--model",
            "gemini-3.5-flash",
        ]
        monkeypatch.setattr(sys, "argv", test_exec_args)
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert run_container.calls == [
            (
                ("executor", "holon/agent-antigravity", ["plan_branch_name", "antigravity-agent", "gemini-3.5-flash"]),
                {
                    "agent_id": "antigravity",
                    "token_reduce": False,
                    "model": "gemini-3.5-flash",
                    "target_worktree": "/work/flow-x",
                },
            )
        ]
        assert self.host["execute_push"].calls == [(("/work/flow-x",), {})]

    def test_main_subcommands_token_reduce_flag(self, monkeypatch):
        run_container = _StubCall(return_value=0)
        monkeypatch.setattr("sandbox_executor.launcher.containers.run_docker_container", run_container)
        test_args = [
            "holon",
            "plan",
            "intent_branch_name",
            "--token-reduce",
            "--agent",
            "antigravity-agent",
            "--model",
            "gemini-3.5-flash",
        ]
        monkeypatch.setattr(sys, "argv", test_args)
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert run_container.calls == [
            (
                ("planner", "holon/agent-antigravity", ["intent_branch_name", "antigravity-agent", "gemini-3.5-flash"]),
                {
                    "agent_id": "antigravity",
                    "token_reduce": True,
                    "model": "gemini-3.5-flash",
                    "target_worktree": "/work/flow-x",
                },
            )
        ]

    def _run_execute_with_failing_push(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], dispatch_exit: int
    ) -> tuple[int, str]:
        self.host["execute_push"].side_effect = RuntimeError("no such branch")
        argv = ["holon", "execute", "plan_branch_name", "--agent", "antigravity-agent", "--model", "m"]
        monkeypatch.setattr(
            "sandbox_executor.launcher.containers.run_docker_container", lambda *_a, **_k: dispatch_exit
        )
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            main()
        return exc_info.value.code, capsys.readouterr().err

    def test_execute_push_failure_after_a_successful_dispatch_exits_1_with_the_error(self, monkeypatch, capsys):
        code, err = self._run_execute_with_failing_push(monkeypatch, capsys, 0)
        assert code == 1
        assert "Error: no such branch" in err

    def test_execute_push_failure_after_a_failed_dispatch_keeps_the_dispatch_exit_code(self, monkeypatch, capsys):
        code, err = self._run_execute_with_failing_push(monkeypatch, capsys, 2)
        assert code == 2
        assert "no such branch" not in err

    def test_console_script_entrypoint_registered(self):
        eps = [ep for ep in importlib.metadata.entry_points(group="console_scripts") if ep.name == "holon"]
        assert len(eps) == 1
        holon_ep = eps[0]
        assert holon_ep.value == "sandbox_executor.cli:main"
        loaded_main = holon_ep.load()
        assert loaded_main is main

    def test_console_script_entrypoint_dispatch(self, monkeypatch):
        run_container = _StubCall(return_value=0)
        monkeypatch.setattr("sandbox_executor.launcher.containers.run_docker_container", run_container)
        holon_ep = next(
            (ep for ep in importlib.metadata.entry_points(group="console_scripts") if ep.name == "holon"),
            None,
        )
        assert holon_ep is not None, "Console script entrypoint 'holon' not found in distribution metadata"
        loaded_entrypoint = holon_ep.load()
        monkeypatch.setattr(sys, "argv", ["holon", "intent", "intents/test.json"])
        with pytest.raises(SystemExit) as exc_info:
            loaded_entrypoint()
        assert exc_info.value.code == 0
        assert run_container.calls == [
            (
                ("intent-creator", "holon/orchestrator", []),
                {"agent_id": "antigravity", "intent_file": "intents/test.json", "target_worktree": "/work/flow-x"},
            )
        ]

    def test_main_help(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["holon", "--help"])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        capsys.readouterr()

    @pytest.mark.parametrize("flag", ["-v", "--version"])
    def test_main_version(self, monkeypatch, capsys, flag):
        monkeypatch.setattr(sys, "argv", ["holon", flag])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert "holon 0.1.0" in capsys.readouterr().out

    def test_main_version_fallback(self, monkeypatch, capsys):
        def _missing(_name: str) -> str:
            raise importlib.metadata.PackageNotFoundError

        monkeypatch.setattr(importlib.metadata, "version", _missing)
        monkeypatch.setattr(sys, "argv", ["holon", "--version"])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert "holon 0.1.0" in capsys.readouterr().out

    def test_run_docker_catches_oserror(self, monkeypatch):
        def _missing(*_a: Any, **_k: Any) -> Any:
            raise FileNotFoundError("docker not found")

        monkeypatch.setattr(subprocess, "run", _missing)
        res = _run_docker("version")
        assert res.returncode == 127
        assert "docker not found" in res.stderr


class TestRunDockerContainerWorktree:
    def test_a_stale_repo_url_is_dropped_and_changes_nothing(self, monkeypatch, capsys):
        docker = DockerEnvFileRecorder()
        _patch_docker_env(monkeypatch, session_mounts=[], run_stub=docker)
        stale = f"https://x-access-token:{make_gh_probe()}@github.com/myorg/myrepo.git"
        base_env = {"GITHUB_TOKEN": "secret_token", "HOLON_AGENT_EFFORT": "high"}

        def run_with(env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
            with monkeypatch.context() as mp:
                _set_env(mp, env, clear=True)
                code = run_docker_container("planner", "img", ["branch"], agent_id="antigravity")
                capsys.readouterr()
            assert code == 0
            # why: the recorder replaces the env-file path, a fresh temporary name each run
            return docker.argvs[-1], docker.env_files[-1]

        baseline = run_with(base_env)
        with_stale = run_with({**base_env, "HOLON_REPO_URL": stale})

        assert with_stale == baseline
        assert not any("HOLON_REPO_URL" in a for a in with_stale[0])
        assert "HOLON_REPO_URL" not in with_stale[1]

    def test_github_token_stays_in_the_env_file_and_out_of_the_echo(self, monkeypatch, capsys):
        docker = DockerEnvFileRecorder()
        run_stub = _StubCall(side_effect=docker)
        _patch_docker_env(monkeypatch, session_mounts=[], run_stub=run_stub)
        sample = make_gh_probe()
        _set_env(monkeypatch, {"GITHUB_TOKEN": sample}, clear=True)
        code = run_docker_container("planner", "img", ["branch"], agent_id="antigravity")
        assert code == 0
        assert sample not in capsys.readouterr().out
        assert sample not in " ".join(run_stub.calls[0][0][0])
        assert [forwarded["GITHUB_TOKEN"] for forwarded in docker.env_files] == [sample]

    def test_a_role_without_a_valid_worktree_fails_before_docker_runs(self, monkeypatch, capsys, tmp_path):
        monkeypatch.setattr(shutil, "which", lambda *_a, **_k: "/usr/bin/docker")
        docker = _RecordingDocker(outcome=subprocess.CompletedProcess([], 0))
        _set_env(monkeypatch, {}, clear=True)
        monkeypatch.setattr(subprocess, "run", docker)
        for worktree in (None, str(tmp_path)):
            code = run_docker_container(
                "planner", "holon/agent-pi", ["branch"], agent_id="pi", target_worktree=worktree
            )
            assert code == 1
            assert "Error:" in capsys.readouterr().err
        assert docker.argv == []


class TestSharedRoleDispatch:
    @pytest.fixture(autouse=True)
    def _stub_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.host = _patch_host_publish(monkeypatch)

    def test_normalise_agent_id_and_image_resolution(self):
        from sandbox_executor.agent_defaults import UnmappedAgentRunnerError
        from sandbox_executor.cli import normalise_agent_id, resolve_role_image

        assert normalise_agent_id("claude-agent") == "claude"
        assert normalise_agent_id("agent-codex") == "codex"
        assert resolve_role_image("planner", "claude") == "holon/agent-claude"
        assert resolve_role_image("executor", "claude-agent") == "holon/agent-claude"
        assert resolve_role_image("intent-creator", "claude") == "holon/orchestrator"
        # why: image selection follows agent_defaults (#93), so an unmapped runner fails instead of guessing an image
        with pytest.raises(UnmappedAgentRunnerError):
            resolve_role_image("executor", "newrunner")
        assert resolve_role_image("intent-creator", "newrunner") == "holon/orchestrator"

    def test_per_stage_commands_route_through_dispatch_role_agent(self, monkeypatch):
        dispatch_stub = _StubCall(return_value=0)
        monkeypatch.setattr("sandbox_executor.cli.dispatch_role_agent", dispatch_stub)
        cases = [
            (["holon", "intent", "intents/test.json"], ("intent-creator", None, None, [])),
            (
                ["holon", "plan", "I-1-x/_", "--agent", "claude-agent", "--model", "claude-opus-5-5"],
                ("planner", "claude-agent", "claude-opus-5-5", ["I-1-x/_", "claude-agent", "claude-opus-5-5"]),
            ),
            (
                ["holon", "execute", "I-1-x/P-1/_", "--agent", "claude-agent", "--model", "claude-opus-5-5"],
                ("executor", "claude-agent", "claude-opus-5-5", ["I-1-x/P-1/_", "claude-agent", "claude-opus-5-5"]),
            ),
        ]
        for argv, expected in cases:
            dispatch_stub.calls.clear()
            monkeypatch.setattr(sys, "argv", argv)
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == 0
            assert len(dispatch_stub.calls) == 1
            assert dispatch_stub.calls[0][0] == expected
            assert dispatch_stub.calls[0][1]["target_worktree"] == "/work/flow-x"

    def test_execute_of_a_refused_over_budget_plan_exits_non_zero_with_a_message(self, monkeypatch, capsys):
        from sandbox_executor.entrypoint.executor import OVER_BUDGET_EXIT_CODE

        dispatch_stub = _StubCall(return_value=0)
        monkeypatch.setattr("sandbox_executor.cli.dispatch_role_agent", dispatch_stub)
        argv = ["holon", "execute", "I-1-x/P-1/_", "--agent", "claude-agent", "--model", "claude-opus-5-5"]
        message = (
            f"Error: plan I-1-x/P-1/_ is over its entropy budget and was not executed (exit code "
            f"{OVER_BUDGET_EXIT_CODE}); its execution branch records the over_budget row. Re-plan it within the "
            "budget, or add an explicit sub-intent list."
        )
        for code in (OVER_BUDGET_EXIT_CODE, 1, 0):
            dispatch_stub.return_value = code
            monkeypatch.setattr(sys, "argv", argv)
            with pytest.raises(SystemExit) as exc_info:
                main()
            # why: the exit status passes through, so 'holon execute ... && holon review ...' stops here
            assert exc_info.value.code == code
            err = capsys.readouterr().err
            if code == OVER_BUDGET_EXIT_CODE:
                assert message in err.splitlines()
            else:
                assert "over its entropy budget" not in err, code

    def test_dispatch_role_agent_uses_runner_image(self, monkeypatch):
        from sandbox_executor.cli import dispatch_role_agent

        run_container = _StubCall(return_value=0)
        monkeypatch.setattr("sandbox_executor.launcher.containers.run_docker_container", run_container)
        rc = dispatch_role_agent(
            "executor",
            "claude-agent",
            "claude-opus-5-5",
            ["I-1-x/P-1/_", "claude-agent", "claude-opus-5-5"],
            target_worktree="/repo",
            token_reduce=True,
            mitm_web=True,
        )
        assert rc == 0
        assert run_container.calls == [
            (
                ("executor", "holon/agent-claude", ["I-1-x/P-1/_", "claude-agent", "claude-opus-5-5"]),
                {
                    "agent_id": "claude",
                    "token_reduce": True,
                    "model": "claude-opus-5-5",
                    "mitm_web": True,
                    "target_worktree": "/repo",
                },
            )
        ]


def test_redact_cli_error_keeps_messages_without_url_credentials(monkeypatch):
    monkeypatch.setenv("HOLON_PROXY_URL", "http://127.0.0.1:3128")
    message = "Checkpoint file is not valid JSON: Expecting value: line 1 column 1"

    assert cli.redact_cli_error(ValueError(message)) == message


def _confine_git_lookups(monkeypatch, root):
    real_exists = os.path.exists
    root_str = str(root)

    def fake_exists(path):
        text = os.fspath(path)
        if os.path.basename(text) == ".git" and not text.startswith(root_str + os.sep):
            return False
        return real_exists(path)

    monkeypatch.setattr(os.path, "exists", fake_exists)


def _find_git_root_within_deadline(start_dir, deadline_seconds=5.0):
    import threading

    result: dict[str, str] = {}
    worker = threading.Thread(target=lambda: result.update(root=cli._find_git_root(start_dir=start_dir)), daemon=True)
    worker.start()
    worker.join(timeout=deadline_seconds)
    return not worker.is_alive(), result.get("root")


def test_find_git_root_terminates_without_a_git_ancestor(tmp_path, monkeypatch):
    nested = tmp_path / "a" / "b" / "c"
    nested.mkdir(parents=True)
    _confine_git_lookups(monkeypatch, tmp_path)
    monkeypatch.setattr(os, "getcwd", lambda: str(nested))
    monkeypatch.setattr(proxy_paths, "__file__", str(nested / "cli.py"))

    finished, root = _find_git_root_within_deadline(str(nested))

    assert finished, "_find_git_root did not return within its deadline"
    assert root == os.path.abspath(nested)


def test_find_git_root_returns_the_nearest_git_ancestor(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    nested = repo / "x" / "y"
    nested.mkdir(parents=True)
    (repo / ".git").mkdir()
    _confine_git_lookups(monkeypatch, tmp_path)

    finished, root = _find_git_root_within_deadline(str(nested))

    assert finished, "_find_git_root did not return within its deadline"
    assert root == str(repo)
