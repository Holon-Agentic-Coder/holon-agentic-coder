import atexit
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from typing import Any

from sandbox_executor import agent_runner_base, agent_runner_cleanup, local_llm
from sandbox_executor.agent_attribution import attribution_off_settings, place_settings_arg
from sandbox_executor.env_resolve import env_value
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.runners import runner_spec_for
from sandbox_executor.runners.antigravity import supports_effort as antigravity_supports_effort

logger = logging.getLogger(__name__)


def _clear_dir_contents(path: str, raise_on_error: bool = False) -> None:
    items = agent_runner_cleanup._list_clearable_entries(path, raise_on_error)
    if items is None:
        return
    for item in items:
        item_path = os.path.join(path, item)
        try:
            agent_runner_cleanup._remove_dir_entry(item_path)
        except Exception as e:
            if raise_on_error:
                raise
            print(f"Warning: Failed to remove {item_path}: {e}", file=sys.stderr)


def cleanup_target_worktree(target_worktree: str, raise_on_error: bool = False) -> None:
    if not os.path.lexists(target_worktree):
        return
    try:
        agent_runner_cleanup._check_forbidden_root(target_worktree)
        if os.path.ismount(target_worktree):
            _clear_dir_contents(target_worktree, raise_on_error=raise_on_error)
        elif os.path.islink(target_worktree):
            os.unlink(target_worktree)
        elif os.path.isdir(target_worktree):
            agent_runner_cleanup._rmtree(target_worktree)
        else:
            os.remove(target_worktree)
    except Exception as e:
        if raise_on_error:
            raise RuntimeError(f"Failed to clean up existing target worktree {target_worktree}: {e}") from e
        print(f"Warning: Failed to clean up target worktree {target_worktree}: {e}", file=sys.stderr)


cleanup_repo_dir = cleanup_target_worktree

# why: shared by the host dispatcher bind mount and the in-container entrypoint so the two can never drift apart.
SANDBOX_WORKSPACE_MOUNT = "/home/holon/.holon-sandbox/workspace"

# why: the mounted .venv is the host's, and the mount's root-created parents are not writable by the holon user.
SANDBOX_UV_PROJECT_ENVIRONMENT = "/home/holon/.cache/holon-venv"

# why: UV_FROZEN stops a stage from rewriting uv.lock.
SANDBOX_UV_ENV = {"UV_PROJECT_ENVIRONMENT": SANDBOX_UV_PROJECT_ENVIRONMENT, "UV_FROZEN": "1"}
SANDBOX_XDIST_AUTO_WORKERS_ENV = "PYTEST_XDIST_AUTO_NUM_WORKERS"
# why: `-n auto` sees the VM's 18 CPUs despite `--cpus=2` and starts 18 workers; 4 workers measured 160 s and 1.9 GiB
# why: peak anon memory versus 361 s and 5.9 GiB on 2026-12-05.
SANDBOX_XDIST_AUTO_WORKERS = "4"

INTENT_CREATOR_ROLE = "intent-creator"
PLANNER_ROLE = "planner"
REVIEW_LOOP_ROLE = "review-loop"
EXECUTOR_ROLE = "executor"
CONFLICT_RESOLVER_ROLE = "conflict-resolver"

# why: the host fetches the base before and pushes after, so role containers never touch the remote; the conflict
# why: resolver needs the host's in-progress merge (MERGE_HEAD and the unmerged index) in place.
HOST_WORKTREE_ROLES: frozenset[str] = frozenset(
    {INTENT_CREATOR_ROLE, PLANNER_ROLE, REVIEW_LOOP_ROLE, EXECUTOR_ROLE, CONFLICT_RESOLVER_ROLE}
)

# why: earlier releases forwarded these; a stale value is dropped silently rather than forwarded or treated as an error.
RETIRED_ENV_VARS: frozenset[str] = frozenset({"HOLON_REPO_URL"})


def get_workspace_dir() -> str:
    target_worktree = env_value("HOLON_TARGET_WORKTREE")
    if target_worktree:
        return target_worktree

    in_sandbox_explicit = (
        env_value("HOLON_IN_SANDBOX", "").lower() in ("1", "true", "yes")
        or bool(env_value("HOLON_ROLE"))
        or os.path.exists("/.dockerenv")
    )
    in_sandbox_heuristic = os.getenv("USER") == "holon" or os.getenv("USERNAME") == "holon"
    if in_sandbox_heuristic and not in_sandbox_explicit:
        logger.warning("using heuristic sandbox detection; set HOLON_IN_SANDBOX=1 to suppress this.")
    in_sandbox = in_sandbox_explicit or in_sandbox_heuristic

    return os.path.expanduser("~/.holon-sandbox/workspace") if in_sandbox else os.path.expanduser("~/.holon/repo")


class AgentRunner:
    uses_stdin: bool = False

    def __init__(self, agent_id: str, binary_name: str, model_flag: str) -> None:
        self.agent_id = agent_id
        self.binary_name = binary_name
        self.model_flag = model_flag
        self._resolved_version: str | None = None

    def build_cmd(
        self,
        model_name: str,
        prompt_file: str | None = None,
        intent_file: str | None = None,
        full_prompt: str = "",
    ) -> list[str]:
        raise NotImplementedError

    def compose_cmd(self, model_name: str, full_prompt: str) -> list[str]:
        raise NotImplementedError

    def build_command(self, prompt: str, model_name: str) -> list[str]:
        return self.compose_cmd(model_name, prompt)

    def get_version(self) -> str:
        raise NotImplementedError


class StandardAgentRunner(AgentRunner):
    uses_stdin: bool = True

    def __init__(  # noqa: PLR0913
        self,
        agent_id: str,
        binary_name: str,
        model_flag: str,
        prefix: list[str] | None = None,
        suffix: list[str] | None = None,
        env_mappings: list[agent_runner_base.EnvMapping] | None = None,
        bypass_flags: list[str] | None = None,
    ) -> None:
        super().__init__(agent_id, binary_name, model_flag)
        self.prefix = prefix or []
        # why: emitted only while skip_permissions_enabled(); never routed through a settings value.
        self.bypass_flags = bypass_flags or []
        self.suffix = suffix or []
        self.env_mappings = env_mappings or []
        self._ephemeral_files: list[str] = []

    @property
    def required_keys(self) -> list[str]:
        spec = runner_spec_for(self.agent_id)
        return list(spec.api_key_env_vars) if spec else []

    def _write_ephemeral_config_files(self, config_files: dict[str, str]) -> None:
        base_home = os.path.realpath(os.path.expanduser("~"))
        if not base_home.endswith(os.sep):
            base_home += os.sep
        for rel_path, content in config_files.items():
            full_dest = os.path.realpath(os.path.expanduser(rel_path))
            if not full_dest.startswith(base_home):
                raise ValueError(f"Path traversal detected in config_files path: {rel_path}")
            agent_runner_cleanup._make_private_dirs(os.path.dirname(full_dest))
            agent_runner_cleanup._write_private_file(full_dest, content)
            self._ephemeral_files.append(full_dest)
        if self._ephemeral_files:
            atexit.register(self.cleanup_ephemeral_credentials)

    def _apply_secret_bundle(self, bundle: dict[str, Any]) -> None:
        target_agent = bundle.get("agent_id", "")
        if target_agent and target_agent.lower() != self.agent_id:
            return
        api_key = bundle.get("api_key") or bundle.get("token")
        if api_key and self.agent_id != "claude":
            os.environ["HOLON_AGENT_KEY"] = api_key
        self._write_ephemeral_config_files(bundle.get("config_files", {}))

    def resolve_credentials(self) -> None:
        secret_bundle_path = env_value("HOLON_SECRET_BUNDLE_PATH", "/run/secrets/holon_auth.json")
        if not os.path.exists(secret_bundle_path):
            return
        try:
            with open(secret_bundle_path) as f:
                bundle = json.load(f)
            self._apply_secret_bundle(bundle)
        except Exception as e:
            logger.warning("Failed to process secret bundle %s: %s", secret_bundle_path, redact_agent_secrets(str(e)))

    def cleanup_ephemeral_credentials(self) -> None:
        for path in self._ephemeral_files:
            try:
                if os.path.exists(path):
                    if os.path.isdir(path):
                        agent_runner_cleanup._rmtree(path)
                    else:
                        os.remove(path)
            except Exception as e:
                logger.warning(f"Failed to clean up ephemeral file {path}: {e}")
        self._ephemeral_files.clear()

    def validate(self) -> None:
        self.resolve_credentials()

        # why: tiers 2 and 3 belong to the agent's spec: accepted variables, session paths and exemptions.
        spec = runner_spec_for(self.agent_id)
        if spec is None:
            return
        error = spec.check_credentials()
        if error:
            print(error, file=sys.stderr)
            raise CliRefusal()

    def compose_cmd(
        self, model_name: str, full_prompt: str, *, env_overrides: Mapping[str, str] | None = None
    ) -> list[str]:
        prefix = (
            [*self.prefix, *self.bypass_flags]
            if self.bypass_flags and agent_runner_base.skip_permissions_enabled()
            else self.prefix
        )
        cmd = [self.binary_name, *prefix, self.model_flag, model_name, *self.suffix]
        self._append_env_mappings(cmd, env_overrides=env_overrides)
        cmd.append(full_prompt)
        return cmd

    def _append_env_mappings(self, cmd: list[str], env_overrides: Mapping[str, str] | None = None) -> None:
        for mapping in self.env_mappings:
            if env_overrides is not None and mapping.env_var in env_overrides:
                val: str | None = env_overrides[mapping.env_var]
            else:
                val = os.getenv(mapping.env_var)
            if not val:
                continue
            if mapping.is_boolean:
                if val.lower() in ("true", "1", "yes", "on"):
                    cmd.append(mapping.flag)
            else:
                cmd.extend([mapping.flag, val])

    # why: keeps the in-container provider coherent with the host-local model provider.
    def _resolved_provider_overrides(self) -> dict[str, str]:
        if (
            local_llm.normalize_agent_id(self.agent_id) != "pi"
            or not local_llm.local_llm_requested()
            or env_value("HOLON_AGENT_PROVIDER")
        ):
            return {}
        local_prov = env_value(local_llm.ENV_LOCAL_PROVIDER, "").strip()
        if not local_prov:
            agent_dir = env_value(local_llm.ENV_PI_AGENT_DIR, "")
            models_path = os.path.join(agent_dir, "models.json") if agent_dir else ""
            local_prov = agent_runner_base._discover_local_provider_from_models_json(models_path)
        return {"HOLON_AGENT_PROVIDER": local_prov} if local_prov else {}

    def build_cmd(
        self,
        model_name: str,
        prompt_file: str | None = None,
        intent_file: str | None = None,
        full_prompt: str = "",
    ) -> list[str]:
        self.validate()
        env_overrides = self._resolved_provider_overrides()

        if prompt_file:
            agent_runner_base._sync_prompt_file(prompt_file, full_prompt)
            if self.uses_stdin:
                prefix = (
                    [*self.prefix, *self.bypass_flags]
                    if self.bypass_flags and agent_runner_base.skip_permissions_enabled()
                    else self.prefix
                )
                cmd = [self.binary_name, *prefix, self.model_flag, model_name, *self.suffix]
                self._append_env_mappings(cmd, env_overrides=env_overrides)
                return cmd

        return self.compose_cmd(model_name, full_prompt, env_overrides=env_overrides)

    def get_version(self) -> str:
        if self._resolved_version is not None:
            return self._resolved_version

        for arg in ["--version", "-v", "version"]:
            try:
                result = subprocess.run(
                    [self.binary_name, arg],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                )
                if result.returncode != 0:
                    continue
                output = (result.stdout or "") + (result.stderr or "")
                match = re.search(r"(\d+\.\d+\.\d+)", output)
                if match:
                    self._resolved_version = match.group(1)
                    return self._resolved_version
            except subprocess.TimeoutExpired:
                logger.debug("Version check timed out for agent %s", self.agent_id)
                continue
            except Exception as exc:
                logger.debug("Failed to query version for agent %s: %s", self.agent_id, exc)
                continue

        self._resolved_version = "unknown"
        return self._resolved_version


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
        if agent_runner_base.skip_permissions_enabled():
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
            agent_runner_base._sync_prompt_file(prompt_file, full_prompt)
            return self.compose_cmd(model_name, f"@{prompt_file}", stream_json=True)
        return self.compose_cmd(model_name, full_prompt, stream_json=True)

    # why: resolver turns run through run_turn, which decodes stream-json into plain text and token usage.
    def build_command(self, prompt: str, model_name: str) -> list[str]:
        return self.compose_cmd(model_name, prompt, stream_json=True)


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
            env_mappings=kwargs.pop(
                "env_mappings", [agent_runner_base.EnvMapping("HOLON_AGENT_PROVIDER", "--provider")]
            ),
            bypass_flags=kwargs.pop("bypass_flags", None),
            **kwargs,
        )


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
            env_mappings=kwargs.pop(
                "env_mappings", [agent_runner_base.EnvMapping("HOLON_AGENT_SETTINGS", "--settings")]
            ),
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
        return agent_runner_base._with_json_output(self._with_private_settings(cmd))

    def build_command(self, prompt: str, model_name: str) -> list[str]:
        cmd = self.compose_cmd(model_name, prompt)
        return agent_runner_base._with_json_output(
            self._with_private_settings(cmd) if env_value("HOLON_AGENT_SETTINGS") else cmd
        )

    def _with_private_settings(self, cmd: list[str]) -> list[str]:
        default_env = (
            {agent_runner_base.CLAUDE_EXPERIMENTAL_CODE_MODE_ENV: "1"}
            if agent_runner_base.claude_code_mode_enabled()
            else None
        )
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
            env_mappings=kwargs.pop("env_mappings", [agent_runner_base.EnvMapping("HOLON_AGENT_MODE", "--agent")]),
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
                    agent_runner_base.EnvMapping("HOLON_AGENT_OSS_MODE", "--oss", is_boolean=True),
                    agent_runner_base.EnvMapping("HOLON_AGENT_LOCAL_PROVIDER", "--local-provider"),
                    agent_runner_base.EnvMapping("HOLON_AGENT_CONFIG", "-c"),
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
