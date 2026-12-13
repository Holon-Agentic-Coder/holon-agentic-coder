import json
import logging
import os

from sandbox_executor.env_resolve import env_value
from sandbox_executor.redaction import redact_agent_secrets

# why: caplog assertions in tests/test_agent_runner.py key on the shared sandbox_executor.agent_runner logger name,
# why: which this leaf module must keep emitting to after the split.
logger = logging.getLogger("sandbox_executor.agent_runner")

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


def _with_json_output(cmd: list[str]) -> list[str]:
    if "-p" not in cmd or "--output-format" in cmd:
        return cmd
    print_flag = cmd.index("-p")
    return [*cmd[:print_flag], "--output-format", "json", *cmd[print_flag:]]
