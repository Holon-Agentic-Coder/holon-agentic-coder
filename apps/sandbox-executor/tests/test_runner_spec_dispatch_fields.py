from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor import agent_capabilities, review_ensemble_isolation
from sandbox_executor.budget_limits import is_long_thinking_env
from sandbox_executor.claude_credential import HOLON_OAUTH_TOKEN_ENV, pin_claude_credential
from sandbox_executor.runner_dispatch_tables import (
    LONG_THINKING_AGENT_IDS,
    RECOGNISED_RUNNER_COMMANDS,
    WRAPPED_AGENT_PROCESS_NAMES,
)
from sandbox_executor.runners import RUNNER_SPECS, RunnerSpec
from sandbox_executor.runners.antigravity import ANTIGRAVITY_WRITABLE_TMPFS
from sandbox_executor.runners.pi import CONTAINER_HOME
from sandbox_executor.runners.spec import ReviewerPrivateState

from tests.leak_assertions import make_probe

# why: `python -c` puts its working directory first on the import path, so the checked-out package is imported.
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def test_long_thinking_agent_ids_cover_bare_and_agent_suffixed_ids() -> None:
    assert frozenset({"antigravity", "antigravity-agent", "codex", "codex-agent"}) == LONG_THINKING_AGENT_IDS
    assert is_long_thinking_env({"HOLON_AGENT": "Codex-Agent"})
    assert not is_long_thinking_env({"HOLON_AGENT": "claude"})


def test_recognised_runner_commands_keep_unregistered_names_and_leave_pi_out() -> None:
    expected = frozenset({"claude", "codex", "agy", "gemini", "opencode", "aider", "cursor", "antigravity"})
    assert expected == RECOGNISED_RUNNER_COMMANDS
    assert "pi" not in RECOGNISED_RUNNER_COMMANDS


def test_wrapped_agent_process_names_are_codex_only() -> None:
    assert frozenset({"codex"}) == WRAPPED_AGENT_PROCESS_NAMES


def test_reviewer_private_states_match_the_previous_table() -> None:
    states = review_ensemble_isolation._AGENT_STATES
    assert set(states) == set(RUNNER_SPECS)
    assert states["claude"] == ReviewerPrivateState(
        "CLAUDE_CONFIG_DIR",
        "~/.claude",
        ("settings.json",),
        temp_variable="CLAUDE_CODE_TMPDIR",
        login_variable="CLAUDE_SECURESTORAGE_CONFIG_DIR",
    )
    assert states["codex"] == ReviewerPrivateState("CODEX_HOME", "~/.codex", ("auth.json", "config.toml"))
    assert states["pi"] == ReviewerPrivateState(
        "PI_CODING_AGENT_DIR", "~/.pi/agent", ("auth.json", "models.json", "settings.json")
    )
    assert states["opencode"] == ReviewerPrivateState(
        "XDG_DATA_HOME", "~/.local/share", (os.path.join("opencode", "auth.json"), "uv")
    )


def test_antigravity_registry_entry_carries_its_dispatch_fields() -> None:
    antigravity = RUNNER_SPECS["antigravity"]
    writable_dirs = frozenset(
        os.path.relpath(mount.partition(":")[0], CONTAINER_HOME) for mount in ANTIGRAVITY_WRITABLE_TMPFS
    )
    assert antigravity.long_thinking
    assert antigravity.turn_command_names == ("agy", "antigravity")
    assert antigravity.reviewer_private_state == ReviewerPrivateState("HOME", "~", unlinked=writable_dirs)
    assert review_ensemble_isolation.has_private_agent_state("codex-agent")
    assert not review_ensemble_isolation.has_private_agent_state("unknown")


def test_bare_runner_spec_has_neutral_dispatch_defaults() -> None:
    spec = RunnerSpec(agent_id="fake", image="holon/agent-fake", default_model="m", ticker=None, api_key_env_vars=())
    assert spec.long_thinking is False
    assert spec.turn_command_names == ()
    assert spec.wrapped_process_names == ()
    assert spec.reviewer_private_state is None


def test_non_claude_runner_drops_the_forwarded_claude_token() -> None:
    generic_key = make_probe("generic")
    forwarded = {HOLON_OAUTH_TOKEN_ENV: make_probe("oauth"), "HOLON_AGENT_KEY": generic_key}
    pin_claude_credential(forwarded, agent_capabilities.credential_kind("codex"))
    assert forwarded == {"HOLON_AGENT_KEY": generic_key}


@pytest.mark.parametrize(
    "module",
    [
        "runner_dispatch_tables",
        "budget_limits",
        "flow_observability",
        "turns",
        "claude_credential",
        "review_ensemble_isolation",
    ],
)
def test_changed_module_imports_in_a_fresh_interpreter(module: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", f"import sandbox_executor.{module}"],
        cwd=_SRC_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
