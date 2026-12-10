import os
import re
from collections.abc import Callable
from typing import Any

import sandbox_executor.entrypoint.executor.seams as seams
from sandbox_executor.entrypoint.executor.seams import _CLEAN_GIT_ENV_VARS as _CLEAN_GIT_ENV_VARS
from sandbox_executor.entrypoint.executor.seams import _FALLBACK_SAFE_DIRECTORIES as _FALLBACK_SAFE_DIRECTORIES
from sandbox_executor.entrypoint.executor.seams import _MAX_PRINT_LEN as _MAX_PRINT_LEN
from sandbox_executor.entrypoint.executor.seams import _clip_for_print as _clip_for_print
from sandbox_executor.entrypoint.executor.seams import _get_clean_git_env as _get_clean_git_env
from sandbox_executor.entrypoint.executor.seams import _get_local_safe_directories as _get_local_safe_directories
from sandbox_executor.entrypoint.executor.seams import _is_safe_directory as _is_safe_directory
from sandbox_executor.entrypoint.executor.seams import run_cmd as run_cmd
from sandbox_executor.env_resolve import env_value
from sandbox_executor.git import GitRepository
from sandbox_executor.redaction import redact_agent_secrets

_TRUTHY_FLAG_VALUES: tuple[str, ...] = ("1", "true", "yes", "on")
_ACTION_PROVENANCE_KEYS: frozenset[str] = frozenset(
    {"action_origin", "review_severity", "review_iteration", "review_finding_ids"}
)


def is_action_logging_enabled(intent_data: dict[str, Any] | None = None) -> bool:
    flag = env_value("HOLON_ACTION_LOGGING") or env_value("HOLON_RECORD_ACTIONS")
    if flag is not None:
        return flag.lower() in _TRUTHY_FLAG_VALUES
    if env_value("HOLON_ACTION_ORIGIN") or env_value("HOLON_REVIEW_SEVERITY"):
        return True
    if intent_data and (intent_data.keys() & _ACTION_PROVENANCE_KEYS):
        return True
    return "PYTEST_CURRENT_TEST" not in os.environ


def _get_repo(repo_dir: str) -> GitRepository:
    return GitRepository(repo_dir, runner=seams.run_cmd)


def _entrypoint_git_runner(repo_dir: str) -> Callable[[list[str]], str]:
    repo = _get_repo(repo_dir)

    def _run(args: list[str]) -> str:
        res = repo.run(args, check=False)
        if res.returncode != 0:
            raise RuntimeError(f"git {' '.join(args[:2])} failed: {redact_agent_secrets((res.stderr or '').strip())}")
        return res.stdout if isinstance(res.stdout, str) else ""

    return _run


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return default if val is None else float(val)
    except (ValueError, TypeError):
        return default


def _sanitize_string(name: str, fallback: str = "unknown") -> str:
    s = re.sub(r"\s+", "-", name.replace("/", "_"))
    s = re.sub(r"[^a-zA-Z0-9_.-]", "", s)
    s = re.sub(r"-+", "-", s)
    s = re.sub(r"\.+", ".", s)
    s = s[:64].strip(".-")
    return s or fallback
