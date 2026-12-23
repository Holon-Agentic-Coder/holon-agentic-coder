import atexit
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from typing import Any

from sandbox_executor import agent_capabilities, local_llm
from sandbox_executor.agent_id import normalise_agent_id
from sandbox_executor.agent_runner_cleanup import _make_private_dirs, _rmtree, _write_private_file
from sandbox_executor.env_resolve import env_value
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.runners import RUNNER_SPECS

logger = logging.getLogger(__name__)

_TRUTHY = ("1", "true", "yes", "on")
_FALSY = ("0", "false", "no", "off")
ENV_CLAUDE_CODE_MODE = "HOLON_CLAUDE_CODE_MODE"
CLAUDE_EXPERIMENTAL_CODE_MODE_ENV = "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"


def skip_permissions_enabled() -> bool:
    return env_value("HOLON_AGENT_SKIP_PERMISSIONS", "true").lower() in _TRUTHY


def claude_code_mode_enabled() -> bool:
    val = env_value(ENV_CLAUDE_CODE_MODE)
    if val is None:
        return True
    return val.strip().lower() not in _FALSY


class EnvMapping:
    def __init__(self, env_var: str, flag: str, is_boolean: bool = False) -> None:
        self.env_var = env_var
        self.flag = flag
        self.is_boolean = is_boolean


def _with_output_format(cmd: list[str], output_format: str) -> list[str]:
    if "-p" not in cmd or "--output-format" in cmd:
        return cmd
    print_flag = cmd.index("-p")
    return [*cmd[:print_flag], "--output-format", output_format, *cmd[print_flag:]]


class AgentRunner:
    uses_stdin: bool = False
    turn_output_format: str | None = None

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
        cmd = self.compose_cmd(model_name, prompt)
        return cmd if self.turn_output_format is None else _with_output_format(cmd, self.turn_output_format)

    def get_version(self) -> str:
        raise NotImplementedError


def _sync_prompt_file(prompt_file: str, full_prompt: str) -> None:
    if not prompt_file or not os.path.isabs(prompt_file):
        return
    try:
        if os.path.exists(prompt_file):
            with open(prompt_file, encoding="utf-8") as f:
                if f.read() == full_prompt:
                    return
        prompt_dir = os.path.dirname(os.path.abspath(prompt_file))
        if prompt_dir:
            os.makedirs(prompt_dir, exist_ok=True)
        with open(prompt_file, "w", encoding="utf-8") as f:
            f.write(full_prompt)
    except OSError as err:
        logger.warning("Failed to sync prompt file '%s': %s", prompt_file, err)


def _discover_local_provider_from_models_json(models_path: str) -> str:
    if not models_path or not os.path.isfile(models_path):
        return ""
    try:
        with open(models_path, encoding="utf-8") as f:
            m_data = json.load(f)
        provs = m_data.get("providers", {})
        if len(provs) == 1:
            return next(iter(provs.keys()))
        if "local" in provs:
            return "local"
    except (OSError, json.JSONDecodeError, ValueError, TypeError, AttributeError) as err:
        logger.warning("Failed to discover local provider from %s: %s", models_path, redact_agent_secrets(str(err)))
    return ""


class StandardAgentRunner(AgentRunner):
    uses_stdin: bool = True

    def __init__(  # noqa: PLR0913
        self,
        agent_id: str,
        binary_name: str,
        model_flag: str,
        prefix: list[str] | None = None,
        suffix: list[str] | None = None,
        env_mappings: list[EnvMapping] | None = None,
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
        spec = RUNNER_SPECS.get(normalise_agent_id(self.agent_id))
        return list(spec.api_key_env_vars) if spec else []

    def _write_ephemeral_config_files(self, config_files: dict[str, str]) -> None:
        base_home = os.path.realpath(os.path.expanduser("~"))
        if not base_home.endswith(os.sep):
            base_home += os.sep
        for rel_path, content in config_files.items():
            full_dest = os.path.realpath(os.path.expanduser(rel_path))
            if not full_dest.startswith(base_home):
                raise ValueError(f"Path traversal detected in config_files path: {rel_path}")
            _make_private_dirs(os.path.dirname(full_dest))
            _write_private_file(full_dest, content)
            self._ephemeral_files.append(full_dest)
        if self._ephemeral_files:
            atexit.register(self.cleanup_ephemeral_credentials)

    def _apply_secret_bundle(self, bundle: dict[str, Any]) -> None:
        target_agent = bundle.get("agent_id", "")
        if target_agent and target_agent.lower() != self.agent_id:
            return
        api_key = bundle.get("api_key") or bundle.get("token")
        if api_key and agent_capabilities.accepts_generic_agent_key(self.agent_id):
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
                        _rmtree(path)
                    else:
                        os.remove(path)
            except Exception as e:
                logger.warning(f"Failed to clean up ephemeral file {path}: {e}")
        self._ephemeral_files.clear()

    def validate(self) -> None:
        self.resolve_credentials()

        # why: tiers 2 and 3 belong to the agent's spec: accepted variables, session paths and exemptions.
        spec = RUNNER_SPECS.get(normalise_agent_id(self.agent_id))
        if spec is None:
            return
        error = spec.check_credentials()
        if error:
            print(error, file=sys.stderr)
            raise CliRefusal()

    def compose_cmd(
        self, model_name: str, full_prompt: str, *, env_overrides: Mapping[str, str] | None = None
    ) -> list[str]:
        prefix = [*self.prefix, *self.bypass_flags] if self.bypass_flags and skip_permissions_enabled() else self.prefix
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
            not agent_capabilities.supports_local_llm(self.agent_id)
            or not local_llm.local_llm_requested()
            or env_value("HOLON_AGENT_PROVIDER")
        ):
            return {}
        local_prov = env_value(local_llm.ENV_LOCAL_PROVIDER, "").strip()
        if not local_prov:
            agent_dir = env_value(local_llm.ENV_PI_AGENT_DIR, "")
            models_path = os.path.join(agent_dir, "models.json") if agent_dir else ""
            local_prov = _discover_local_provider_from_models_json(models_path)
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
            _sync_prompt_file(prompt_file, full_prompt)
            if self.uses_stdin:
                prefix = (
                    [*self.prefix, *self.bypass_flags]
                    if self.bypass_flags and skip_permissions_enabled()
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
