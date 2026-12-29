import logging
import os

from sandbox_executor.agent_runner_base import (
    CLAUDE_EXPERIMENTAL_CODE_MODE_ENV as CLAUDE_EXPERIMENTAL_CODE_MODE_ENV,
)
from sandbox_executor.agent_runner_base import ENV_CLAUDE_CODE_MODE as ENV_CLAUDE_CODE_MODE
from sandbox_executor.agent_runner_base import AgentRunner as AgentRunner
from sandbox_executor.agent_runner_base import EnvMapping as EnvMapping
from sandbox_executor.agent_runner_base import StandardAgentRunner as StandardAgentRunner
from sandbox_executor.agent_runner_base import claude_code_mode_enabled as claude_code_mode_enabled
from sandbox_executor.agent_runner_cleanup import _OWNER_ONLY_DIR_MODE as _OWNER_ONLY_DIR_MODE
from sandbox_executor.agent_runner_cleanup import _OWNER_ONLY_FILE_MODE as _OWNER_ONLY_FILE_MODE
from sandbox_executor.agent_runner_cleanup import ALLOWED_PARENTS as ALLOWED_PARENTS
from sandbox_executor.agent_runner_cleanup import _check_forbidden_root as _check_forbidden_root
from sandbox_executor.agent_runner_cleanup import _clear_dir_contents as _clear_dir_contents
from sandbox_executor.agent_runner_cleanup import _handle_remove_readonly as _handle_remove_readonly
from sandbox_executor.agent_runner_cleanup import _rmtree as _rmtree
from sandbox_executor.agent_runner_cleanup import _write_private_file as _write_private_file
from sandbox_executor.agent_runner_cleanup import cleanup_repo_dir as cleanup_repo_dir
from sandbox_executor.agent_runner_variants import AntigravityAgentRunner as AntigravityAgentRunner
from sandbox_executor.agent_runner_variants import ClaudeAgentRunner as ClaudeAgentRunner
from sandbox_executor.agent_runner_variants import get_runner as get_runner
from sandbox_executor.agent_runner_variants import runners as runners
from sandbox_executor.env_resolve import env_value

logger = logging.getLogger(__name__)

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
SAVED_FIX_CHECK_ROLE = "saved-fix-check"

# why: the host fetches the base before and pushes after, so role containers never touch the remote; the conflict
# why: resolver needs the host's in-progress merge (MERGE_HEAD and the unmerged index) in place.
HOST_WORKTREE_ROLES: frozenset[str] = frozenset(
    {INTENT_CREATOR_ROLE, PLANNER_ROLE, REVIEW_LOOP_ROLE, EXECUTOR_ROLE, CONFLICT_RESOLVER_ROLE, SAVED_FIX_CHECK_ROLE}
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
