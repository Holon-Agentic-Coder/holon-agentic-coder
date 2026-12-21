from collections.abc import Mapping
from typing import Any

from sandbox_executor.agent_attribution import attribution_off_settings, place_settings_arg
from sandbox_executor.agent_runner_base import (
    CLAUDE_EXPERIMENTAL_CODE_MODE_ENV,
    EnvMapping,
    StandardAgentRunner,
    _sync_prompt_file,
    claude_code_mode_enabled,
    skip_permissions_enabled,
)
from sandbox_executor.env_resolve import env_value
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.runners.antigravity import supports_effort as antigravity_supports_effort


class AntigravityAgentRunner(StandardAgentRunner):
    uses_stdin: bool = False

    def __init__(
        self,
        agent_id: str = "antigravity",
        binary_name: str = "agy",
        model_flag: str = "--model",
        **kwargs: Any,
    ) -> None:
        super().__init__(
            agent_id=agent_id,
            binary_name=binary_name,
            model_flag=model_flag,
            prefix=kwargs.pop("prefix", None),
            suffix=kwargs.pop("suffix", None),
            env_mappings=kwargs.pop("env_mappings", None),
            bypass_flags=kwargs.pop("bypass_flags", None),
            **kwargs,
        )

    def compose_cmd(
        self,
        model_name: str,
        full_prompt: str,
        *,
        stream_json: bool = False,
        env_overrides: Mapping[str, str] | None = None,
    ) -> list[str]:
        # why: read at call time so a changed environment takes effect without re-import.
        prefix = list(self.prefix)
        suffix = list(self.suffix)
        if skip_permissions_enabled():
            prefix.append("--dangerously-skip-permissions")
        effort = env_value("HOLON_AGENT_EFFORT", "medium")
        if antigravity_supports_effort(model_name, effort):
            suffix.extend(["--effort", effort])
        # why: the host pre-flight probe runs the default argv outside run_turn and expects a plain-text reply.
        if stream_json:
            suffix.extend(["--output-format", "stream-json"])
        suffix.append("-p")

        cmd = [self.binary_name, *prefix, self.model_flag, model_name, *suffix]
        self._append_env_mappings(cmd, env_overrides=env_overrides)
        cmd.append(full_prompt)
        return cmd

    def build_cmd(
        self,
        model_name: str,
        prompt_file: str | None = None,
        intent_file: str | None = None,
        full_prompt: str = "",
    ) -> list[str]:
        self.validate()
        if prompt_file:
            _sync_prompt_file(prompt_file, full_prompt)
            return self.compose_cmd(model_name, f"@{prompt_file}", stream_json=True)
        return self.compose_cmd(model_name, full_prompt, stream_json=True)

    # why: resolver turns run through run_turn, which decodes stream-json into plain text and token usage.
    def build_command(self, prompt: str, model_name: str) -> list[str]:
        command = self.compose_cmd(model_name, prompt, stream_json=True)
        return command


class PiAgentRunner(StandardAgentRunner):
    uses_stdin: bool = True

    def __init__(
        self,
        agent_id: str = "pi",
        binary_name: str = "pi",
        model_flag: str = "--model",
        **kwargs: Any,
    ) -> None:
        super().__init__(
            agent_id=agent_id,
            binary_name=binary_name,
            model_flag=model_flag,
            prefix=kwargs.pop("prefix", ["-p"]),
            suffix=kwargs.pop("suffix", None),
            env_mappings=kwargs.pop("env_mappings", [EnvMapping("HOLON_AGENT_PROVIDER", "--provider")]),
            bypass_flags=kwargs.pop("bypass_flags", None),
            **kwargs,
        )


def _with_json_output(cmd: list[str]) -> list[str]:
    if "-p" not in cmd or "--output-format" in cmd:
        return cmd
    print_flag = cmd.index("-p")
    return [*cmd[:print_flag], "--output-format", "json", *cmd[print_flag:]]


class ClaudeAgentRunner(StandardAgentRunner):
    uses_stdin: bool = True

    def __init__(
        self,
        agent_id: str = "claude",
        binary_name: str = "claude",
        model_flag: str = "--model",
        **kwargs: Any,
    ) -> None:
        super().__init__(
            agent_id=agent_id,
            binary_name=binary_name,
            model_flag=model_flag,
            prefix=kwargs.pop("prefix", None),
            suffix=kwargs.pop("suffix", ["-p"]),
            bypass_flags=kwargs.pop(
                "bypass_flags", ["--allow-dangerously-skip-permissions", "--permission-mode", "bypassPermissions"]
            ),
            # why: the raw value serves only the host pre-flight probe; a turn argv carries a private file path.
            env_mappings=kwargs.pop("env_mappings", [EnvMapping("HOLON_AGENT_SETTINGS", "--settings")]),
            **kwargs,
        )

    def build_cmd(
        self,
        model_name: str,
        prompt_file: str | None = None,
        intent_file: str | None = None,
        full_prompt: str = "",
    ) -> list[str]:
        cmd = super().build_cmd(model_name, prompt_file, intent_file, full_prompt)
        return _with_json_output(self._with_private_settings(cmd))

    def build_command(self, prompt: str, model_name: str) -> list[str]:
        cmd = self.compose_cmd(model_name, prompt)
        return _with_json_output(self._with_private_settings(cmd) if env_value("HOLON_AGENT_SETTINGS") else cmd)

    def _with_private_settings(self, cmd: list[str]) -> list[str]:
        default_env = {CLAUDE_EXPERIMENTAL_CODE_MODE_ENV: "1"} if claude_code_mode_enabled() else None
        value = attribution_off_settings(env_value("HOLON_AGENT_SETTINGS"), default_env=default_env)
        return place_settings_arg(cmd, self.model_flag, value)


class OpenCodeAgentRunner(StandardAgentRunner):
    uses_stdin: bool = True

    def __init__(
        self,
        agent_id: str = "opencode",
        binary_name: str = "opencode",
        model_flag: str = "--model",
        **kwargs: Any,
    ) -> None:
        super().__init__(
            agent_id=agent_id,
            binary_name=binary_name,
            model_flag=model_flag,
            prefix=kwargs.pop("prefix", ["run"]),
            suffix=kwargs.pop("suffix", None),
            env_mappings=kwargs.pop("env_mappings", [EnvMapping("HOLON_AGENT_MODE", "--agent")]),
            bypass_flags=kwargs.pop("bypass_flags", None),
            **kwargs,
        )


class CodexAgentRunner(StandardAgentRunner):
    uses_stdin: bool = True

    def __init__(
        self,
        agent_id: str = "codex",
        binary_name: str = "codex",
        model_flag: str = "-m",
        **kwargs: Any,
    ) -> None:
        super().__init__(
            agent_id=agent_id,
            binary_name=binary_name,
            model_flag=model_flag,
            prefix=kwargs.pop("prefix", ["exec"]),
            suffix=kwargs.pop("suffix", None),
            env_mappings=kwargs.pop(
                "env_mappings",
                [
                    EnvMapping("HOLON_AGENT_OSS_MODE", "--oss", is_boolean=True),
                    EnvMapping("HOLON_AGENT_LOCAL_PROVIDER", "--local-provider"),
                    EnvMapping("HOLON_AGENT_CONFIG", "-c"),
                ],
            ),
            bypass_flags=kwargs.pop("bypass_flags", None),
            **kwargs,
        )


# why: one agent runs per container, so a shared HOLON_AGENT_PROVIDER is unambiguous; multi-agent orchestration would
# why: need per-agent provider overrides.
runners = {
    "pi": PiAgentRunner(),
    "claude": ClaudeAgentRunner(),
    "opencode": OpenCodeAgentRunner(),
    "codex": CodexAgentRunner(),
    "antigravity": AntigravityAgentRunner(),
}


def get_runner(agent_name: str) -> StandardAgentRunner:
    agent_id = agent_name.lower().replace("-agent", "").replace("agent-", "")
    if agent_id not in runners:
        supported = ", ".join(sorted(runners.keys()))
        print(f"Error: Unsupported agent '{agent_name}'. Supported agents are: {supported}")
        raise CliRefusal()
    return runners[agent_id]
